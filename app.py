from flask import Flask, render_template, jsonify, request, g, session, redirect, url_for, flash, current_app
import os
from dotenv import load_dotenv
from cryptography.fernet import Fernet
import gzip
import pymysql
import database
import flight_integration
import data_quality
import flight_tracks
import seat_reminders
import sso
import requests
import dateutil.parser
import airportsdata
from datetime import datetime, time, timedelta
import pytz
import json
import math
import re
import socket
import ipaddress
import uuid
import hmac
import hashlib
from urllib.parse import urlparse
import werkzeug.security
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf.csrf import CSRFProtect, CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix
from airlines_data import AIRLINES_ICAO_TO_IATA
from continent_mapping import continent_from_country_code
from china_localization import (
    chinese_airline_name,
    chinese_country_name,
    localized_china_airport,
    localized_china_city,
    bilingual_alliance,
    localized_china_airline_alias,
)
import weather

load_dotenv()

app = Flask(__name__)

# --- Proxy Configuration (Critical for 1Panel/Docker) ---
# Tell Flask to trust headers from the reverse proxy (Nginx).
# x_for=1: Trust the first X-Forwarded-For header (Client IP)
# x_proto=1: Trust X-Forwarded-Proto (HTTP/HTTPS)
# x_host=1: Trust X-Forwarded-Host
# x_port=1: Trust X-Forwarded-Port
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1)

# --- Security Setup ---
# Rate Limiting
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["200 per day", "50 per hour"],
    storage_uri="memory://"
)

# CSRF Protection
csrf = CSRFProtect(app)

@app.errorhandler(CSRFError)
def handle_csrf_error(e):
    return render_template('error.html', reason=e.description), 400

def safe_jsonify_error(e):
    """Return generic error in production, detailed in debug."""
    if app.debug:
        return jsonify({'error': str(e)}), 500
    print(f"Internal Error: {e}") # Log it
    # Two refusals from the database that the user can act on.
    code = e.args[0] if isinstance(e, pymysql.MySQLError) and e.args else None
    if code == 1451:
        return jsonify({'error': 'Other records still use this one, so it cannot be deleted. Change or delete those first.'}), 409
    if code == 1406:
        return jsonify({'error': 'One of the values is too long.'}), 400
    return jsonify({'error': 'An internal error occurred.'}), 500

FLIGHT_NULLABLE_NUMERIC_FIELDS = {
    'airline_id',
    'aircraft_model_id',
    'origin_airport_id',
    'dest_airport_id',
    'distance',
    'duration_scheduled',
    'duration_actual',
}

def normalize_flight_payload(data):
    normalized = dict(data)
    for field in FLIGHT_NULLABLE_NUMERIC_FIELDS:
        if normalized.get(field) == '':
            normalized[field] = None
    for field in ('registration', 'seat_number'):
        if isinstance(normalized.get(field), str):
            normalized[field] = normalized[field].strip().upper()
    if 'flight_number' in normalized:
        normalized['flight_number'] = re.sub(r'\s+', '', str(normalized['flight_number'] or '')).upper()
        if not normalized['flight_number']:
            raise ValueError('Flight number is required.')
    if 'date' in normalized:
        try:
            normalized['date'] = datetime.strptime(str(normalized['date']), '%Y-%m-%d').strftime('%Y-%m-%d')
        except ValueError:
            raise ValueError('Enter a valid flight date.') from None
    return normalized

AEROAPI_CONFIRM_FIELDS = [
    ('std', 'Scheduled Departure'),
    ('atd', 'Actual Departure'),
    ('sta', 'Scheduled Arrival'),
    ('ata', 'Actual Arrival'),
    ('registration', 'Aircraft Registration'),
    ('distance', 'Distance'),
    ('duration_scheduled', 'Scheduled Duration'),
    ('duration_actual', 'Actual Duration'),
    ('origin_terminal', 'Origin Terminal'),
    ('dest_terminal', 'Destination Terminal'),
    ('flight_class', 'Class'),
]

AEROAPI_CONFIRM_FIELD_NAMES = {field for field, _ in AEROAPI_CONFIRM_FIELDS}

def _is_empty_value(value):
    return value is None or value == ''

def _values_equal(local_value, remote_value):
    return str(local_value).strip() == str(remote_value).strip()

def build_aeroapi_field_diffs(local_values, remote_values):
    diffs = []
    for field, label in AEROAPI_CONFIRM_FIELDS:
        remote_value = remote_values.get(field)
        if remote_value is None:
            continue

        local_value = local_values.get(field)
        if _is_empty_value(local_value):
            status = 'missing'
            default_selected = True
        elif _values_equal(local_value, remote_value):
            status = 'same'
            default_selected = False
        else:
            status = 'conflict'
            default_selected = False

        diffs.append({
            'field': field,
            'label': label,
            'local': local_value,
            'remote': remote_value,
            'status': status,
            'default_selected': default_selected
        })
    return diffs

_secret_key = os.environ.get('FLASK_SECRET_KEY')
if not _secret_key:
    raise RuntimeError("FLASK_SECRET_KEY not set in environment. This is required for secure sessions.")
app.secret_key = _secret_key

# Secure session cookie settings
app.config['SESSION_COOKIE_HTTPONLY'] = True
app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
# Cookies are only sent over HTTPS. Set SESSION_COOKIE_SECURE=false in .env
# for plain-HTTP local development only.
app.config['SESSION_COOKIE_SECURE'] = (
    os.environ.get('SESSION_COOKIE_SECURE', 'true').strip().lower() != 'false'
)

# Sessions stay valid for 30 days, so returning to the site (e.g. on a phone)
# does not require logging in again. SESSION_REFRESH_EACH_REQUEST (Flask's
# default) slides the expiry forward on every request, so the 30 days are
# counted from the last visit, not from the login.
app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(days=30)
app.config['SESSION_REFRESH_EACH_REQUEST'] = True

# --- Encryption Setup ---
_MASTER_KEY = os.environ.get('MASTER_SECRET_KEY')
if not _MASTER_KEY:
    raise RuntimeError("MASTER_SECRET_KEY not set. Copy .env.example to .env and fill in the value.")
_fernet = Fernet(_MASTER_KEY.encode())

def _encrypt_api_key(plain: str) -> str:
    return _fernet.encrypt(plain.encode()).decode()

def _decrypt_api_key(cipher: str) -> str:
    return _fernet.decrypt(cipher.encode()).decode()

def _get_user_api_key() -> str:
    """Return the current user's decrypted FlightAware API key. Raises ValueError if not set."""
    encrypted = g.user['api_key_encrypted'] if g.user else None
    if not encrypted:
        raise ValueError("FlightAware API key not configured. Set it via Edit Profile.")
    return _decrypt_api_key(encrypted)

def migrate_airlines_website_url():
    try:
        raw_conn = database._raw_connect()
        cur = raw_conn.cursor()
        cur.execute("""
            SELECT COLUMN_NAME
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = 'airlines'
              AND COLUMN_NAME = 'website_url'
        """)
        if not cur.fetchone():
            cur.execute("ALTER TABLE airlines ADD COLUMN website_url TEXT")
            raw_conn.commit()
            print("Migrated airlines table: added website_url column")
        raw_conn.close()
    except Exception as e:
        if getattr(e, 'args', [None])[0] != 1060:
            print(f"migrate_airlines_website_url error: {e}")

def migrate_airline_logo_metadata():
    try:
        raw_conn = database._raw_connect()
        cur = raw_conn.cursor()
        for column, definition in [('logo_source_url', 'TEXT'), ('logo_file_id', 'VARCHAR(255)')]:
            cur.execute("""
                SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
                WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'airlines' AND COLUMN_NAME = %s
            """, (column,))
            if not cur.fetchone():
                cur.execute(f"ALTER TABLE airlines ADD COLUMN {column} {definition}")
        raw_conn.commit()
        raw_conn.close()
    except Exception as e:
        if getattr(e, 'args', [None])[0] != 1060:
            print(f"migrate_airline_logo_metadata error: {e}")

def migrate_flight_aeroapi_jobs():
    try:
        raw_conn = database._raw_connect()
        cur = raw_conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS flight_aeroapi_jobs (
                id                  INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
                user_id             INT NOT NULL,
                flight_id           INT NOT NULL,
                job_type            VARCHAR(40) NOT NULL,
                run_at_utc          DATETIME NOT NULL,
                status              VARCHAR(30) NOT NULL DEFAULT 'pending',
                attempt_count       INT NOT NULL DEFAULT 0,
                last_error          TEXT,
                last_result_summary TEXT,
                created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                UNIQUE KEY uq_aeroapi_job_flight_type (flight_id, job_type),
                INDEX idx_aeroapi_jobs_due (status, run_at_utc),
                INDEX idx_aeroapi_jobs_user (user_id),
                CONSTRAINT fk_aeroapi_jobs_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT,
                CONSTRAINT fk_aeroapi_jobs_flight_tenant FOREIGN KEY (flight_id, user_id) REFERENCES flights (id, user_id) ON DELETE RESTRICT
            ) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci
        """)
        raw_conn.commit()
        raw_conn.close()
    except Exception as e:
        print(f"migrate_flight_aeroapi_jobs error: {e}")

def migrate_flight_integration_tables():
    """Apply the idempotent CREATE TABLE migrations used by integrations."""
    directory = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'migrations')
    try:
        with database._raw_connect() as raw_conn, raw_conn.cursor() as cur:
            for filename in ('20261026_flight_integration.sql', '20261208_flight_seat_reminders.sql'):
                with open(os.path.join(directory, filename), encoding='utf-8') as fh:
                    sql = '\n'.join(line for line in fh.read().splitlines() if not line.strip().startswith('--'))
                for statement in (part.strip() for part in sql.split(';')):
                    if statement:
                        cur.execute(statement)
            raw_conn.commit()
    except Exception as e:
        print(f"migrate_flight_integration_tables error: {e}")

# --- Migrate users DB at startup ---
def migrate_flights_track_data():
    try:
        raw_conn = database._raw_connect()
        cur = raw_conn.cursor()
        cur.execute("""
            SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'flights' AND COLUMN_NAME = 'track_data'
        """)
        if not cur.fetchone():
            cur.execute("ALTER TABLE flights ADD COLUMN track_data MEDIUMTEXT")
            raw_conn.commit()
            print("Migrated flights table: added track_data column")
        raw_conn.close()
    except Exception as e:
        if getattr(e, 'args', [None])[0] != 1060:
            print(f"migrate_flights_track_data error: {e}")

with app.app_context():
    database.migrate_users_db()
    migrate_airlines_website_url()
    migrate_airline_logo_metadata()
    migrate_flight_aeroapi_jobs()
    migrate_flights_track_data()
    migrate_flight_integration_tables()

# Optional single sign-on through a trusted cookie from a sibling app (see sso.py).
SSO_CONFIG = sso.config()


def _sso_cookie_present():
    return bool(SSO_CONFIG and request.cookies.get(SSO_CONFIG['cookie_name']))


def _load_sso_user():
    if not SSO_CONFIG or request.endpoint == 'static':
        return None
    username = sso.username_for_token(request.cookies.get(SSO_CONFIG['cookie_name'], ''), SSO_CONFIG)
    if not username:
        return None
    conn = database.get_users_db()
    try:
        return conn.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
    finally:
        conn.close()


# --- Auth Middleware ---
@app.before_request
def load_logged_in_user():
    g.via_sso = False
    user_id = session.get('user_id')
    if user_id is None:
        g.user = None
    else:
        conn = database.get_users_db()
        g.user = conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        conn.close()
        # Long-lived sessions can be revoked centrally: the session carries the
        # auth_epoch it was issued with, and password changes bump the user's
        # epoch in the DB. A mismatch means the cookie outlived a credential
        # change (or a forced logout) and must not be honored anymore.
        if g.user is not None:
            session_epoch = session.get('auth_epoch', 0) or 0
            user_epoch = g.user.get('auth_epoch') or 0
            if session_epoch != user_epoch:
                session.clear()
                g.user = None
            elif not session.permanent:
                # Upgrade sessions issued before long-lived cookies existed, so
                # already-logged-in users gain the 30-day cookie without having
                # to log in again after a deploy.
                session.permanent = True
    if g.user is None:
        g.user = _load_sso_user()
        g.via_sso = g.user is not None

@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, 'db', None)
    if db is not None:
        db.close()

def login_required(view):
    import functools
    @functools.wraps(view)
    def wrapped_view(**kwargs):
        if g.user is None:
            return redirect(url_for('login'))
        return view(**kwargs)
    return wrapped_view

# --- Auth Routes ---
@app.route('/register', methods=('GET', 'POST'))
@limiter.limit("5 per hour")
def register():
    if request.method == 'POST':
        username = request.form['username'].lower()
        password = request.form['password']
        invitation_code = request.form.get('invitation_code')
        error = None

        if not username:
            error = 'Username is required.'
        elif not password:
            error = 'Password is required.'
        elif invitation_code != os.environ.get('INVITATION_CODE'):
            error = 'Invalid invitation code.'
        
        if error is None:
            conn = database.get_users_db()
            try:
                password_hash = werkzeug.security.generate_password_hash(password)
                conn.execute(
                    'INSERT INTO users (username, password_hash) VALUES (?, ?)',
                    (username, password_hash)
                )
                conn.commit()
                flash('Registration successful. Please log in.', 'success')
                return redirect(url_for('login'))
            except Exception as e:
                if 'Duplicate entry' in str(e) or 'UNIQUE' in str(e):
                    error = f"User {username} is already registered."
                else:
                    error = str(e)
            finally:
                conn.close()

        flash(error, 'error')

    return render_template('register.html')

@app.route('/login', methods=('GET', 'POST'))
@limiter.limit("10 per minute")
def login():
    next_path = request.args.get('next', '')
    if not re.fullmatch(r'/flights/[1-9][0-9]*/seat', next_path):
        next_path = url_for('index')
    if request.method == 'POST':
        username = request.form['username'].lower()
        password = request.form['password']
        conn = database.get_users_db()
        error = None
        user = conn.execute('SELECT * FROM users WHERE username = ?', (username,)).fetchone()
        conn.close()

        if user is None:
            error = 'Incorrect username.'
        elif not werkzeug.security.check_password_hash(user['password_hash'], password):
            error = 'Incorrect password.'

        if error is None:
            session.clear()
            session.permanent = True  # keep-alive cookie: valid for PERMANENT_SESSION_LIFETIME (30 days)
            session['user_id'] = user['id']
            session['auth_epoch'] = user.get('auth_epoch') or 0
            # flash('Login successful!') # Optional, maybe too noisy? User asked for it. 
            # Actually, standard UX: redirect to index. But user specifically asked for "login success" feedback.
            # Usually index page is enough, but let's add it if they want.
            # But wait, index page might not show flash? Let's assume templates support it (we will add it).
            # Let's add it.
            flash('Login successful!', 'success')
            return redirect(next_path)

        flash(error, 'error')

    sso_login = None
    if SSO_CONFIG:
        sso_login = {'url': sso.login_url(SSO_CONFIG, request.host_url.rstrip('/') + next_path), 'name': SSO_CONFIG['provider_name']}
    return render_template('login.html', sso_login=sso_login)

@app.route('/api/profile/update', methods=['POST'])
@login_required
def update_profile():
    data = request.json
    new_username = data.get('username')
    new_password = data.get('password')
    
    if not new_username:
        return jsonify({'error': 'Username is required'}), 400
        
    new_username = new_username.lower()
        
    conn = database.get_users_db()
    try:
        # Check if username exists (if changed)
        if new_username != g.user['username']:
            existing = conn.execute('SELECT id FROM users WHERE username = ?', (new_username,)).fetchone()
            if existing:
                return jsonify({'error': 'Username already taken'}), 400
            
            conn.execute('UPDATE users SET username = ? WHERE id = ?', (new_username, g.user['id']))
            # Note: We do NOT rename the database file. It stays user_<original_name>.db to avoid complexity.
            
        if new_password:
            password_hash = werkzeug.security.generate_password_hash(new_password)
            # Bumping auth_epoch invalidates every previously issued session
            # cookie (they were issued with the old epoch). The current device
            # receives the new epoch below, so it stays logged in.
            new_epoch = (g.user.get('auth_epoch') or 0) + 1
            conn.execute(
                'UPDATE users SET password_hash = ?, auth_epoch = ? WHERE id = ?',
                (password_hash, new_epoch, g.user['id'])
            )
        else:
            new_epoch = None

        conn.commit()
        if new_epoch is not None:
            session['auth_epoch'] = new_epoch
        return jsonify({'message': 'Profile updated successfully'})
    except Exception as e:
        return safe_jsonify_error(e)
    finally:
        conn.close()

@app.route('/api/profile/api-key', methods=['GET'])
@login_required
def get_api_key_status():
    configured = bool(g.user['api_key_encrypted'])
    return jsonify({'configured': configured})

@app.route('/api/profile/api-key', methods=['POST'])
@login_required
def save_api_key():
    data = request.json
    api_key = data.get('api_key', '').strip()
    if not api_key:
        return jsonify({'error': 'API key is required'}), 400
    try:
        encrypted = _encrypt_api_key(api_key)
        conn = database.get_users_db()
        conn.execute('UPDATE users SET api_key_encrypted = ? WHERE id = ?', (encrypted, g.user['id']))
        conn.commit()
        conn.close()
        return jsonify({'message': 'API key saved successfully'})
    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/logout')
def logout():
    session.clear()
    # Signed in through SSO: log out at the provider too, or the cookie logs us straight back in.
    if _sso_cookie_present():
        target = sso.logout_url(SSO_CONFIG, url_for('index', _external=True))
        if target:
            return redirect(target)
    return redirect(url_for('login'))

@app.route('/profile')
@app.route('/flights')
@app.route('/flights/upcoming')
@app.route('/flights/completed')
@app.route('/library')
@app.route('/data-check')
# Register the homepage first so url_for('index') uses it for login and SSO.
@app.route('/')
@login_required
def index():
    # Pass user info to template for profile display
    user_info = {
        'id': g.user['id'],
        'username': g.user['username']
    }
    return render_template('index.html', user=user_info)

@app.route('/flights/<int:flight_id>/seat', methods=['GET', 'POST'])
def edit_flight_seat(flight_id):
    if g.user is None:
        return redirect(url_for('login', next=url_for('edit_flight_seat', flight_id=flight_id)))
    user_id = g.user['id']
    conn = database.get_db()
    row = conn.execute("""
        SELECT flight_number, date, seat_number, seat_type FROM flights WHERE id = ? AND user_id = ?
    """, (flight_id, user_id)).fetchone()
    if row is None:
        return render_template('error.html', reason='Flight not found.'), 404

    number, date, seat_number, seat_type = row
    choices = list(seat_reminders.SEAT_TYPES)
    if seat_type and seat_type not in choices:
        choices.append(seat_type)
    error = None
    if request.method == 'POST':
        seat_number = request.form.get('seat_number', '').strip()
        seat_type = request.form.get('seat_type', '').strip()
        if len(seat_number) > 20 or (seat_type and seat_type not in choices):
            error = 'Enter a seat number up to 20 characters and choose a seat type.'
        else:
            conn.execute("UPDATE flights SET seat_number = ?, seat_type = ? WHERE id = ? AND user_id = ?",
                         (seat_number or None, seat_type or None, flight_id, user_id))
            conn.commit()
            flash('Seat details saved.', 'success')
            # Carry the confirmation in the URL as well as the session flash:
            # in-app browsers (e.g. Telegram) may drop the flash cookie on
            # redirect, which made a successful save look like no reaction.
            return redirect(url_for('edit_flight_seat', flight_id=flight_id, saved=1), code=303)
    return render_template('flight_seat.html', number=number, date=date, seat_number=seat_number,
                           seat_type=seat_type, choices=choices, error=error,
                           saved=request.args.get('saved') == '1'), 400 if error else 200

@app.get('/service-worker.js')
@limiter.exempt
def service_worker():
    response = app.send_static_file('service-worker.js')
    response.headers['Cache-Control'] = 'no-cache'
    return response


@app.after_request
def compress_json(response):
    """Flight lists are large and repetitive; text assets are compressed by the proxy."""
    if (response.mimetype != 'application/json' or response.direct_passthrough or response.is_streamed
            or 'Content-Encoding' in response.headers or (response.content_length or 0) < 1024):
        return response
    response.vary.add('Accept-Encoding')
    if request.accept_encodings['gzip'] > 0:
        response.set_data(gzip.compress(response.get_data(), 5))
        response.headers['Content-Encoding'] = 'gzip'
    return response


@app.route('/api/health')
@limiter.exempt
def health():
    return jsonify({"status": "ok"})

def _internal_bearer_token_matches():
    expected = os.environ.get('INTERNAL_SERVICE_TOKEN', '').strip()
    if not expected:
        return False
    header = request.headers.get('Authorization', '')
    prefix = 'Bearer '
    if not header.startswith(prefix):
        return False
    return hmac.compare_digest(header[len(prefix):], expected)

def _normalize_internal_flight_number(value):
    flight_number = re.sub(r'\s+', '', str(value or '')).upper()
    match = re.fullmatch(r'([A-Z]{3})([0-9][A-Z0-9]*)', flight_number)
    if match:
        iata_prefix = AIRLINES_ICAO_TO_IATA.get(match.group(1))
        if iata_prefix:
            return f"{iata_prefix}{match.group(2)}"
    return flight_number


def _normalize_flight_aliases(value, primary_flight_number=None, default_source='manual'):
    if value is None:
        return []
    if isinstance(value, str):
        value = re.split(r'[,;\n]+', value)
    if not isinstance(value, list):
        value = [value]

    primary = _normalize_internal_flight_number(primary_flight_number)
    aliases = []
    seen = set()
    for entry in value:
        if isinstance(entry, dict):
            raw_number = entry.get('flightNumber') or entry.get('flight_number') or entry.get('number')
            alias_type = str(entry.get('type') or entry.get('aliasType') or 'codeshare').strip().lower()
            is_booked = bool(entry.get('isBookedNumber') or entry.get('is_booked_number'))
            source = str(entry.get('source') or default_source).strip().lower() or default_source
        else:
            raw_number = entry
            alias_type = 'codeshare'
            is_booked = False
            source = default_source
        number = _normalize_internal_flight_number(raw_number)
        if not number or number == primary or number in seen:
            continue
        if alias_type not in {'codeshare', 'tracking', 'other'}:
            alias_type = 'other'
        seen.add(number)
        aliases.append({
            'flight_number': number,
            'alias_type': alias_type,
            'is_booked_number': is_booked,
            'source': source[:30],
        })
    return aliases


def _resolve_alias_airline_id(conn, user_id, flight_number):
    match = re.fullmatch(r'([A-Z0-9]{2})([0-9][A-Z0-9]*)', flight_number or '')
    if not match:
        return None
    row = conn.execute(
        "SELECT id FROM airlines WHERE user_id = ? AND UPPER(iata_code) = ? LIMIT 1",
        (user_id, match.group(1)),
    ).fetchone()
    return row[0] if row else None


def replace_flight_codeshares(conn, user_id, flight_id, aliases):
    """Replace the codeshare aliases for one flight, preserving other alias types."""
    conn.execute(
        "DELETE FROM flight_aliases WHERE flight_id = ? AND user_id = ? AND alias_type = 'codeshare'",
        (flight_id, user_id),
    )
    for alias in aliases:
        airline_id = _resolve_alias_airline_id(conn, user_id, alias['flight_number'])
        conn.execute(
            """INSERT INTO flight_aliases
               (user_id, flight_id, flight_number, alias_type, airline_id, is_booked_number, source)
               VALUES (?, ?, ?, ?, ?, ?, ?)
               ON DUPLICATE KEY UPDATE alias_type = VALUES(alias_type), airline_id = VALUES(airline_id),
                   is_booked_number = VALUES(is_booked_number), source = VALUES(source)""",
            (
                user_id, flight_id, alias['flight_number'], alias['alias_type'], airline_id,
                1 if alias['is_booked_number'] else 0, alias['source'],
            ),
        )


def _flight_aliases_for_user(conn, user_id, flight_id=None):
    query = """SELECT fa.flight_id, fa.flight_number, fa.alias_type, fa.airline_id,
                      fa.is_booked_number, fa.source, al.name AS airline_name
               FROM flight_aliases fa
               LEFT JOIN airlines al ON al.id = fa.airline_id AND al.user_id = fa.user_id
               WHERE fa.user_id = ?"""
    params = [user_id]
    if flight_id is not None:
        query += " AND fa.flight_id = ?"
        params.append(flight_id)
    query += " ORDER BY fa.id"
    cursor = conn.execute(query, params)
    columns = [description[0] for description in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _normalize_internal_flight_payload(data):
    supplied_flight_number = data.get('flightNumber') or data.get('flight_number')
    flight_number = _normalize_internal_flight_number(supplied_flight_number)
    date_value = str(data.get('date') or '').strip()
    if not flight_number:
        return None, 'flightNumber is required'
    if not date_value:
        return None, 'date is required'
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date_value):
        return None, 'date must be YYYY-MM-DD'
    try:
        datetime.strptime(date_value, '%Y-%m-%d')
    except ValueError:
        return None, 'date must be a valid YYYY-MM-DD date'
    # everInbox is deliberately a transport boundary: it sends only what appeared
    # in the message.  Operating-carrier and codeshare decisions belong to everfly
    # and are made from AeroAPI data after the minimal record has been created.
    payload = {'flight_number': flight_number, 'date': date_value, 'aliases': []}
    # Terminals printed on the booking; anything unrecognisable is dropped.
    for key, field in (('originTerminal', 'origin_terminal'), ('destinationTerminal', 'dest_terminal')):
        terminal = flight_integration.normalize_terminal(data.get(key))
        if terminal:
            payload[field] = terminal
    for key, field in (('seatNumber', 'seat_number'), ('previousSeatNumber', 'previous_seat_number')):
        value = data.get(key)
        if value is not None:
            seat = value.strip().upper() if isinstance(value, str) else ''
            if not re.fullmatch(r'[0-9]{1,3}[A-Z]', seat):
                return None, key + ' must be a row number followed by a seat letter'
            payload[field] = seat
    source, error = _normalize_external_source(data.get('source'))
    if error:
        return None, error
    if source:
        payload['source'] = source
    return payload, None

def _normalize_external_source(value):
    """Optional {service, id} naming the record in another service a flight came from."""
    if value in (None, '', {}):
        return None, None
    if not isinstance(value, dict):
        return None, 'source must be an object with service and id'
    service = str(value.get('service') or '').strip().lower()
    external_id = str(value.get('id') or '').strip()
    if not re.fullmatch(r'[a-z0-9_-]{1,40}', service):
        return None, 'source.service must be 1-40 characters of a-z, 0-9, _ or -'
    if not external_id or len(external_id) > 160:
        return None, 'source.id must be 1-160 characters'
    return {'service': service, 'id': external_id}, None

def _configured_internal_username():
    return os.environ.get('EVERFLY_INTERNAL_USERNAME', '').strip()

def _run_as_user(user_id, fn):
    """Run fn with g.user set to user_id.

    Internal requests aren't logged-in sessions, so g.user isn't populated the normal
    way -- update_single_flight_from_aeroapi() needs it for the API key. Best effort:
    errors are logged, never raised.
    """
    previous_user = getattr(g, 'user', None)
    try:
        users_conn = database.get_users_db()
        try:
            g.user = users_conn.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()
        finally:
            users_conn.close()
        if g.user:
            return fn()
    except Exception as e:
        print(f"internal aeroapi update error for user {user_id}: {e}")
    finally:
        g.user = previous_user
    return None

def _internal_user_id(conn):
    username = _configured_internal_username()
    if not username:
        return None
    row = conn.execute("SELECT id FROM users WHERE username = ? LIMIT 1", (username,)).fetchone()
    if not row:
        return None
    return row['id'] if isinstance(row, dict) else row[0]

def create_internal_flight_record(conn, payload, username):
    cur = conn.execute("SELECT id FROM users WHERE username = ? LIMIT 1", (username,))
    user_row = cur.fetchone()
    if not user_row:
        raise LookupError(f"Configured everfly user not found: {username}")
    user_id = user_row['id'] if isinstance(user_row, dict) else user_row[0]
    cur = conn.execute(
        "INSERT INTO flights (user_id, date, flight_number) VALUES (?, ?, ?)",
        (user_id, payload['date'], payload['flight_number']),
    )
    flight_id = cur.lastrowid
    _apply_internal_flight_seat(conn, user_id, flight_id, payload)
    replace_flight_codeshares(conn, user_id, flight_id, payload.get('aliases', []))
    try:
        schedule_flight_aeroapi_jobs(conn, user_id, flight_id)
    except Exception as e:
        print(f"schedule_flight_aeroapi_jobs error for internal flight {flight_id}: {e}")
    if payload.get('_request_key'):
        conn.execute(
            "INSERT INTO internal_flight_requests (request_key, username, payload_hash, flight_id) VALUES (?, ?, ?, ?)",
            (payload['_request_key'], username, payload['_payload_hash'], flight_id),
        )
    if payload.get('source'):
        flight_integration.add_external_ref(conn, user_id, flight_id, payload['source']['service'], payload['source']['id'])
    created = flight_integration.flight_snapshot(conn, user_id, flight_id)
    flight_integration.record_event(conn, user_id, flight_id, 'created', {}, created)
    conn.commit()

    _run_as_user(user_id, lambda: _safely_auto_update_new_flight(flight_id))
    try:
        flight_integration.apply_source_terminals(conn, user_id, flight_id, payload.get('origin_terminal'), payload.get('dest_terminal'))
        if flight_integration.record_change(conn, user_id, flight_id, created, 'updated'):
            conn.commit()
    except Exception as e:
        print(f"flight event error for internal flight {flight_id}: {e}")
        conn.rollback()

    return {
        'id': flight_id,
        'user_id': user_id,
        'date': payload['date'],
        'flight_number': payload['flight_number'],
        'codeshares': payload.get('aliases', []),
    }

@app.route('/api/internal/flights', methods=['POST'])
@csrf.exempt
@limiter.exempt
def create_internal_flight():
    if not _internal_bearer_token_matches():
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    payload, error = _normalize_internal_flight_payload(request.get_json(silent=True) or {})
    if error:
        return jsonify({'ok': False, 'error': error}), 400
    username = _configured_internal_username()
    if not username:
        return jsonify({'ok': False, 'error': 'EVERFLY_INTERNAL_USERNAME is required'}), 500
    request_key = request.headers.get('Idempotency-Key', '').strip()
    if request_key and not re.fullmatch(r'[A-Za-z0-9:_-]{1,128}', request_key):
        return jsonify({'ok': False, 'error': 'invalid Idempotency-Key'}), 400
    conn = database.get_db()
    lock_name = None
    try:
        if request_key:
            lock_name = hashlib.sha256((username + ':' + request_key).encode()).hexdigest()
            acquired = conn.execute("SELECT GET_LOCK(?, 10)", (lock_name,)).fetchone()
            if not acquired or acquired[0] != 1:
                lock_name = None
                return jsonify({'ok': False, 'error': 'request is still processing'}), 409
            payload_hash = hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()
            # Locking read sees a concurrent request's committed record under REPEATABLE READ.
            existing = conn.execute(
                "SELECT payload_hash, flight_id FROM internal_flight_requests WHERE request_key = ? AND username = ? FOR UPDATE",
                (request_key, username),
            ).fetchone()
            if existing:
                if existing[0] != payload_hash:
                    return jsonify({'ok': False, 'error': 'idempotency key reused with different payload'}), 409
                return jsonify({'ok': True, 'flight': {'id': existing[1]}, 'replayed': True}), 200
            payload['_request_key'] = request_key
            payload['_payload_hash'] = payload_hash
        if payload.get('source'):
            # One flight per source record: a retry without an idempotency key, or a
            # resend after a restart, returns the flight created the first time.
            user_id = _internal_user_id(conn)
            existing_id = user_id and flight_integration.find_ref(conn, user_id, payload['source']['service'], payload['source']['id'])
            if existing_id:
                return jsonify({'ok': True, 'flight': {'id': existing_id}, 'existing': True}), 200
        flight = create_internal_flight_record(conn, payload, username)
        return jsonify({'ok': True, 'flight': flight}), 201
    except LookupError as e:
        conn.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 404
    except Exception as e:
        conn.rollback()
        return safe_jsonify_error(e)
    finally:
        # Roll back read-only/error transactions before releasing the advisory lock.
        conn.rollback()
        if lock_name:
            conn.execute("SELECT RELEASE_LOCK(?)", (lock_name,))

def _internal_flight_view(conn, user_id, flight_id):
    flight = flight_integration.flight_snapshot(conn, user_id, flight_id)
    if flight is None:
        flight = flight_integration.cancelled_snapshot(conn, user_id, flight_id)
    if flight is not None:
        row = conn.execute('SELECT seat_number FROM flights WHERE id = ? AND user_id = ?',
                           (flight_id, user_id)).fetchone()
        if row:
            flight['seat_number'] = row[0]
        flight['refs'] = flight_integration.refs_for_flight(conn, user_id, flight_id)
    return flight

def _internal_request_user(conn):
    """(user_id, error_response) for internal endpoints acting on the configured user."""
    if not _internal_bearer_token_matches():
        return None, (jsonify({'ok': False, 'error': 'unauthorized'}), 401)
    if not _configured_internal_username():
        return None, (jsonify({'ok': False, 'error': 'EVERFLY_INTERNAL_USERNAME is required'}), 500)
    user_id = _internal_user_id(conn)
    if not user_id:
        return None, (jsonify({'ok': False, 'error': 'configured everfly user not found'}), 404)
    return user_id, None

@app.route('/api/internal/flights/lookup', methods=['GET'])
@limiter.exempt
def lookup_internal_flight():
    """Find a flight by its source record, or by flight number and date."""
    conn = database.get_db()
    try:
        user_id, error = _internal_request_user(conn)
        if error:
            return error
        service = request.args.get('service', '').strip().lower()
        external_id = request.args.get('id', '').strip()
        flight_id = None
        if service and external_id:
            flight_id = flight_integration.find_ref(conn, user_id, service, external_id)
        elif request.args.get('flightNumber') and request.args.get('date'):
            number = _normalize_internal_flight_number(request.args.get('flightNumber'))
            flight_id = flight_integration.find_by_number_and_date(conn, user_id, number, request.args.get('date').strip())
        else:
            return jsonify({'ok': False, 'error': 'service+id or flightNumber+date is required'}), 400
        flight = _internal_flight_view(conn, user_id, flight_id) if flight_id else None
        return jsonify({'ok': True, 'flight': flight})
    except Exception as e:
        return safe_jsonify_error(e)
    finally:
        conn.rollback()

def _apply_internal_flight_seat(conn, user_id, flight_id, payload):
    seat = payload.get('seat_number')
    if not seat:
        return False
    updated = conn.execute(
        """UPDATE flights SET seat_number = ? WHERE id = ? AND user_id = ?
           AND (NULLIF(TRIM(seat_number), '') IS NULL OR UPPER(TRIM(seat_number)) = ?)
           AND COALESCE(UPPER(TRIM(seat_number)), '') <> ?""",
        (seat, flight_id, user_id, payload.get('previous_seat_number'), seat),
    )
    return updated.rowcount > 0


@app.route('/api/internal/flights/<int:flight_id>', methods=['PATCH'])
@csrf.exempt
@limiter.exempt
def update_internal_flight(flight_id):
    """Apply a confirmed change (new date, flight number and/or airports) from another service.

    Schedule and actual times belonged to the old flight, so they are cleared and the
    AeroAPI jobs are rebuilt; a best-effort refill runs right away.
    """
    conn = database.get_db()
    try:
        user_id, error = _internal_request_user(conn)
        if error:
            return error
        before = flight_integration.flight_snapshot(conn, user_id, flight_id)
        if before is None:
            cancelled = flight_integration.cancelled_snapshot(conn, user_id, flight_id)
            if cancelled:
                return jsonify({'ok': False, 'error': 'flight is cancelled', 'flight': cancelled}), 409
            return jsonify({'ok': False, 'error': 'flight not found'}), 404
        data = request.get_json(silent=True) or {}
        payload, error = _normalize_internal_flight_payload({
            'flightNumber': data.get('flightNumber') or before['flight_number'],
            'date': data.get('date') or before['date'],
            'originTerminal': data.get('originTerminal'),
            'destinationTerminal': data.get('destinationTerminal'),
            'seatNumber': data.get('seatNumber'),
            'previousSeatNumber': data.get('previousSeatNumber'),
        })
        if error:
            return jsonify({'ok': False, 'error': error}), 400
        # AeroAPI only fills empty airports, so a rebooking to another airport has to say so.
        moved_airports = {}
        for key, column in (('origin', 'origin_airport_id'), ('destination', 'dest_airport_id')):
            code = data.get(key)
            if code is None:
                continue
            code = code.strip().upper() if isinstance(code, str) else ''
            if not re.fullmatch(r'[A-Z]{3}', code):
                return jsonify({'ok': False, 'error': key + ' must be a three-letter IATA airport code'}), 400
            if before.get(key) and before[key] != code:
                moved_airports[column] = code
        if payload['flight_number'] == before['flight_number'] and payload['date'] == before['date'] and not moved_airports:
            terminal_changed = flight_integration.apply_source_terminals(
                conn, user_id, flight_id, payload.get('origin_terminal'), payload.get('dest_terminal'))
            seat_changed = _apply_internal_flight_seat(conn, user_id, flight_id, payload)
            if terminal_changed:
                flight_integration.record_change(conn, user_id, flight_id, before, 'updated')
            conn.commit()
            return jsonify({'ok': True, 'changed': terminal_changed or seat_changed,
                            'flight': _internal_flight_view(conn, user_id, flight_id)})
        # Times and terminals belonged to the old flight.
        conn.execute(
            """UPDATE flights SET date = ?, flight_number = ?, std = NULL, sta = NULL, atd = NULL, ata = NULL,
                   dep_time_scheduled = NULL, arr_time_scheduled = NULL, dep_time_actual = NULL, arr_time_actual = NULL,
                   duration_scheduled = NULL, duration_actual = NULL, origin_terminal = NULL, dest_terminal = NULL
               WHERE id = ? AND user_id = ?""",
            (payload['date'], payload['flight_number'], flight_id, user_id),
        )
        for column, code in moved_airports.items():
            # An unknown airport is left empty for AeroAPI to fill rather than kept wrong.
            airport_id = _run_as_user(user_id, lambda code=code: get_or_create_airport(None, code, conn))
            conn.execute(f"UPDATE flights SET {column} = ?, distance = NULL WHERE id = ? AND user_id = ?",
                         (airport_id, flight_id, user_id))
        flight_integration.apply_source_terminals(conn, user_id, flight_id, payload.get('origin_terminal'), payload.get('dest_terminal'))
        conn.execute("DELETE FROM flight_aeroapi_jobs WHERE flight_id = ? AND user_id = ?", (flight_id, user_id))
        _apply_internal_flight_seat(conn, user_id, flight_id, payload)
        schedule_flight_aeroapi_jobs(conn, user_id, flight_id)
        flight_integration.record_change(conn, user_id, flight_id, before, 'changed')
        conn.commit()
        refilled_from = flight_integration.flight_snapshot(conn, user_id, flight_id)
        _run_as_user(user_id, lambda: _safely_auto_update_new_flight(flight_id))
        if flight_integration.record_change(conn, user_id, flight_id, refilled_from, 'updated'):
            conn.commit()
        return jsonify({'ok': True, 'changed': True, 'flight': _internal_flight_view(conn, user_id, flight_id)})
    except Exception as e:
        conn.rollback()
        return safe_jsonify_error(e)
    finally:
        conn.rollback()

@app.route('/api/internal/flights/<int:flight_id>/cancel', methods=['POST'])
@csrf.exempt
@limiter.exempt
def cancel_internal_flight(flight_id):
    """Archive a cancelled flight: it leaves statistics and maps but stays recoverable."""
    conn = database.get_db()
    try:
        user_id, error = _internal_request_user(conn)
        if error:
            return error
        data = request.get_json(silent=True) or {}
        existing = flight_integration.cancelled_snapshot(conn, user_id, flight_id)
        if existing and flight_integration.flight_snapshot(conn, user_id, flight_id) is None:
            return jsonify({'ok': True, 'alreadyCancelled': True, 'flight': existing})
        summary = flight_integration.archive_flight(conn, user_id, flight_id,
                                                    reason=str(data.get('reason') or ''), source=str(data.get('service') or ''))
        if summary is None:
            return jsonify({'ok': False, 'error': 'flight not found'}), 404
        conn.commit()
        return jsonify({'ok': True, 'flight': _internal_flight_view(conn, user_id, flight_id)})
    except Exception as e:
        conn.rollback()
        return safe_jsonify_error(e)
    finally:
        conn.rollback()

@app.route('/api/internal/flight-events', methods=['GET'])
@limiter.exempt
def list_internal_flight_events():
    """Change feed for the configured user, read by cursor: ?after=<last id>&limit=<n>."""
    conn = database.get_db()
    try:
        user_id, error = _internal_request_user(conn)
        if error:
            return error
        try:
            after = max(0, int(request.args.get('after') or 0))
            limit = max(1, min(int(request.args.get('limit') or 100), 500))
        except ValueError:
            return jsonify({'ok': False, 'error': 'after and limit must be integers'}), 400
        events = flight_integration.list_events(conn, user_id, after, limit)
        return jsonify({'ok': True, 'events': events, 'nextCursor': events[-1]['id'] if events else after})
    except Exception as e:
        return safe_jsonify_error(e)
    finally:
        conn.rollback()

@app.route('/api/internal/flight-seat-reminders', methods=['GET'])
@limiter.exempt
def list_internal_flight_seat_reminders():
    conn = database.get_db()
    user_id, error = _internal_request_user(conn)
    if error:
        return error
    reminders = seat_reminders.due_reminders(conn, user_id, datetime.now(pytz.utc),
                                             include_departure=request.args.get('include_departure') == '1')
    return jsonify({'reminders': reminders})

@app.route('/api/internal/flight-seat-reminders/<int:flight_id>/sent', methods=['POST'])
@csrf.exempt
@limiter.exempt
def acknowledge_internal_flight_seat_reminder(flight_id):
    conn = database.get_db()
    user_id, error = _internal_request_user(conn)
    if error:
        return error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': 'Expected a reminder object'}), 400
    date, number, phase = (data.get(key) for key in ('date', 'flight_number', 'phase'))
    if (phase not in seat_reminders.PHASES or not isinstance(date, str)
            or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', date)
            or not isinstance(number, str) or not 1 <= len(number) <= 30):
        return jsonify({'error': 'Invalid reminder identity'}), 400
    seat_reminders.mark_sent(conn, user_id, flight_id, date, number, phase)
    conn.commit()
    return jsonify({'ok': True})

# --- Helper Functions ---
def query_db(query, args=(), one=False):
    if not g.user: return None # Security check
    conn = database.get_db()
    cur = conn.execute(query, args)
    if cur.description is None:
        return None
    cols = [d[0] for d in cur.description]
    rv = [dict(zip(cols, row)) for row in cur.fetchall()]
    return (rv[0] if rv else None) if one else rv

def execute_db(query, args=()):
    if not g.user: raise Exception("Unauthorized")
    conn = database.get_db()
    try:
        cur = conn.execute(query, args)
        conn.commit()
        lastrowid = cur.lastrowid
        # conn.close() # Managed by teardown
        return lastrowid
    except Exception as e:
        conn.rollback()
        # conn.close() # Managed by teardown
        raise e

TENANT_RELATIONSHIPS = {
    'airports': {
        'city_id': 'cities',
    },
    'flights': {
        'airline_id': 'airlines',
        'aircraft_model_id': 'aircraft_models',
        'origin_airport_id': 'airports',
        'dest_airport_id': 'airports',
    },
}

def validate_tenant_relationships(conn, table_name, data, uid):
    """Reject relationship IDs that are not owned by the current user."""
    for field, related_table in TENANT_RELATIONSHIPS.get(table_name, {}).items():
        related_id = data.get(field)
        if related_id in (None, ''):
            continue
        row = conn.execute(
            f"SELECT 1 FROM {related_table} WHERE id = ? AND user_id = ?",
            (related_id, uid)
        ).fetchone()
        if not row:
            raise ValueError(f"Invalid {field}: related record does not belong to current user")


AIRLINE_ALLIANCE_ALIASES = {
    'skyteam': 'SkyTeam',
    '天合联盟': 'SkyTeam',
    'star alliance': 'Star Alliance',
    '星空联盟': 'Star Alliance',
    'oneworld': 'Oneworld',
    '寰宇一家': 'Oneworld',
}


def normalize_airline_payload(data):
    """Keep airline alliance, loyalty program and member number semantically separate."""
    normalized = dict(data)
    for field in ('name', 'iata_code', 'icao_code', 'callsign', 'country',
                  'alliance', 'frequent_flyer_program', 'frequent_flyer_id',
                  'website_url'):
        if field not in normalized or normalized[field] is None:
            continue
        value = str(normalized[field]).strip()
        normalized[field] = value or None

    alliance = normalized.get('alliance')
    if alliance:
        normalized['alliance'] = bilingual_alliance(AIRLINE_ALLIANCE_ALIASES.get(alliance.casefold(), alliance))

    for code_field in ('iata_code', 'icao_code', 'callsign'):
        if normalized.get(code_field):
            normalized[code_field] = normalized[code_field].upper()

    code = normalized.get('iata_code') or AIRLINES_ICAO_TO_IATA.get(normalized.get('icao_code'))
    localized_name = chinese_airline_name(code)
    if localized_name:
        normalized['name'] = localized_name
        normalized['country'] = chinese_country_name('CN')
    elif normalized.get('name'):
        normalized['name'] = localized_china_airline_alias(normalized['name'])

    member_number = normalized.get('frequent_flyer_id')
    if member_number:
        normalized['frequent_flyer_id'] = re.sub(r'[\s-]+', '', member_number).upper()
    return normalized


def normalize_entity_names(table_name, data):
    data = dict(data)
    if table_name == 'airlines':
        return normalize_airline_payload(data)
    if table_name == 'cities' and data.get('name'):
        data['name'] = localized_china_city(data['name'], data.get('country_code'))
        country = chinese_country_name(data.get('country_code'))
        if country:
            data['country'] = country
    if table_name == 'airports':
        iata = str(data.get('iata_code') or '').upper()
        icao = str(data.get('icao_code') or '').upper()
        info = airportsdata.load('IATA').get(iata) if iata else None
        if not info and icao:
            info = airportsdata.load('ICAO').get(icao)
        localized = localized_china_airport(info, iata=iata, icao=icao) if info else None
        if localized:
            data['name'] = localized['airport']
    return data

# --- CRUD Routes Generation Helper ---
def create_crud_routes(endpoint, table_name, columns):
    # GET all
    @app.route(f'/api/{endpoint}', methods=['GET'], endpoint=f'get_{endpoint}')
    @login_required
    def get_all():
        rows = query_db(f"SELECT * FROM {table_name} WHERE user_id = ?", (g.user['id'],))
        return jsonify(rows)

    # POST create
    @app.route(f'/api/{endpoint}', methods=['POST'], endpoint=f'create_{endpoint}')
    @login_required
    def create_item():
        data = request.json
        codeshare_input_present = table_name == 'flights' and 'codeshare_flight_numbers' in data
        codeshare_aliases = (
            _normalize_flight_aliases(data.get('codeshare_flight_numbers'), data.get('flight_number'))
            if codeshare_input_present else None
        )
        valid_data = {k: v for k, v in data.items() if k in columns}

        if table_name == 'airlines':
            valid_data = normalize_airline_payload(valid_data)
        elif table_name in ('cities', 'airports'):
            valid_data = normalize_entity_names(table_name, valid_data)
        
        # Normalize empty strings to None only for numeric/decimal fields in airports
        if table_name == 'airports':
            for field in ['lat', 'lon', 'city_id']:
                if valid_data.get(field) == '':
                    valid_data[field] = None

        # Special logic for flights duration
        # Special logic for flights duration
        if table_name == 'flights':
            try:
                valid_data = normalize_flight_payload(valid_data)
            except ValueError as e:
                return jsonify({'error': str(e)}), 400

        if table_name == 'cities':
            derived_continent = continent_from_country_code(valid_data.get('country_code'))
            if derived_continent:
                valid_data['continent'] = derived_continent

        if not valid_data:
             return jsonify({'error': 'No valid data provided'}), 400
        
        valid_data['user_id'] = g.user['id']
        cols = ', '.join(valid_data.keys())
        placeholders = ', '.join(['?'] * len(valid_data))
        values = list(valid_data.values())
        
        try:
            validate_tenant_relationships(database.get_db(), table_name, valid_data, g.user['id'])
            new_id = execute_db(f"INSERT INTO {table_name} ({cols}) VALUES ({placeholders})", values)
            if table_name == 'flights':
                conn = database.get_db()
                _sync_flight_durations(conn, g.user['id'], new_id)
                if codeshare_aliases is not None:
                    replace_flight_codeshares(conn, g.user['id'], new_id, codeshare_aliases)
                conn.commit()
                safely_schedule_flight_aeroapi_jobs(database.get_db(), g.user['id'], new_id)
                _safely_auto_update_new_flight(new_id)
            new_item = query_db(f"SELECT * FROM {table_name} WHERE id = ? AND user_id = ?", (new_id, g.user['id']), one=True)
            return jsonify(new_item), 201
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return safe_jsonify_error(e)

    # PUT update
    @app.route(f'/api/{endpoint}/<int:id>', methods=['PUT'], endpoint=f'update_{endpoint}')
    @login_required
    def update_item(id):
        data = request.json
        codeshare_input_present = table_name == 'flights' and 'codeshare_flight_numbers' in data
        codeshare_aliases = (
            _normalize_flight_aliases(data.get('codeshare_flight_numbers'), data.get('flight_number'))
            if codeshare_input_present else None
        )
        valid_data = {k: v for k, v in data.items() if k in columns}

        if table_name == 'airlines':
            valid_data = normalize_airline_payload(valid_data)
        elif table_name in ('cities', 'airports'):
            valid_data = normalize_entity_names(table_name, valid_data)
        
        # Normalize empty strings to None only for numeric/decimal fields in airports
        if table_name == 'airports':
            for field in ['lat', 'lon', 'city_id']:
                if valid_data.get(field) == '':
                    valid_data[field] = None

        # Special logic for flights duration
        if table_name == 'flights':
            try:
                valid_data = normalize_flight_payload(valid_data)
            except ValueError as e:
                return jsonify({'error': str(e)}), 400
            # Durations follow the times (see _sync_flight_durations). Removing a time also
            # removes the duration that was calculated from it.
            previous = query_db("SELECT std, sta, atd, ata FROM flights WHERE id = ? AND user_id = ?",
                                (id, g.user['id']), one=True) or {}
            for field, times in flight_tracks.DURATION_FIELDS.items():
                if any(key in valid_data and not valid_data[key] and previous.get(key) for key in times):
                    valid_data[field] = None

        if table_name == 'cities' and 'country_code' in valid_data:
            derived_continent = continent_from_country_code(valid_data.get('country_code'))
            if derived_continent:
                valid_data['continent'] = derived_continent

        if not valid_data and codeshare_aliases is None:
            return jsonify({'error': 'No valid data provided'}), 400

        try:
            if valid_data:
                set_clause = ', '.join([f"{k} = ?" for k in valid_data.keys()])
                values = list(valid_data.values())
                values.extend([id, g.user['id']])
                validate_tenant_relationships(database.get_db(), table_name, valid_data, g.user['id'])
                execute_db(f"UPDATE {table_name} SET {set_clause} WHERE id = ? AND user_id = ?", values)
            if table_name == 'flights':
                conn = database.get_db()
                _sync_flight_durations(conn, g.user['id'], id)
                if codeshare_aliases is not None:
                    replace_flight_codeshares(conn, g.user['id'], id, codeshare_aliases)
                conn.commit()
                safely_schedule_flight_aeroapi_jobs(database.get_db(), g.user['id'], id)
            if table_name == 'airports' and 'timezone' in valid_data:
                conn = database.get_db()
                _sync_airport_flight_durations(conn, g.user['id'], id)
                conn.commit()
            updated_item = query_db(f"SELECT * FROM {table_name} WHERE id = ? AND user_id = ?", (id, g.user['id']), one=True)
            return jsonify(updated_item)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except Exception as e:
            return safe_jsonify_error(e)

    # DELETE
    @app.route(f'/api/{endpoint}/<int:id>', methods=['DELETE'], endpoint=f'delete_{endpoint}')
    @login_required
    def delete_item(id):
        try:
            if table_name == 'flights':
                # Scheduled updates block the deletion. execute_db commits both together.
                database.get_db().execute(
                    "DELETE FROM flight_aeroapi_jobs WHERE flight_id = ? AND user_id = ?", (id, g.user['id']))
            execute_db(f"DELETE FROM {table_name} WHERE id = ? AND user_id = ?", (id, g.user['id']))
            return jsonify({'message': 'Deleted', 'id': id})
        except Exception as e:
            return safe_jsonify_error(e)


# --- Define Entities ---
# Schema columns for validation (excluding id)
# Schema columns for validation (excluding id)
cities_cols = ['name', 'country', 'country_code', 'timezone', 'continent']
airports_cols = ['name', 'iata_code', 'icao_code', 'city_id', 'lat', 'lon', 'terminals', 'timezone']
airlines_cols = ['name', 'iata_code', 'icao_code', 'callsign', 'country', 'alliance', 'frequent_flyer_program', 'frequent_flyer_id', 'website_url', 'logo_url', 'logo_source_url', 'logo_file_id']
aircraft_cols = ['manufacturer', 'model', 'series', 'subtype', 'tags_generation', 'tags_engine', 'tags_winglets', 'tags_config', 'name']
flights_cols = ['date', 'flight_number', 'airline_id', 'aircraft_model_id', 'origin_airport_id', 'dest_airport_id',
                'dep_time_scheduled', 'arr_time_scheduled', 'seat_number', 'seat_type', 'flight_class', 'note',
                'origin_terminal', 'dest_terminal', 'tag_generation', 'tag_winglets', 'tag_config',
                'registration', 'distance', 'duration_scheduled', 'duration_actual',
                'std', 'atd', 'sta', 'ata']

# --- Auto-Migration Helper ---
def migrate_schema():
    """No-op in MySQL mode — schema is fully managed via schema_mysql.sql."""
    pass

create_crud_routes('cities', 'cities', cities_cols)
create_crud_routes('airports', 'airports', airports_cols)
create_crud_routes('airlines', 'airlines', airlines_cols)
create_crud_routes('aircraft_models', 'aircraft_models', aircraft_cols)
create_crud_routes('flights', 'flights', flights_cols)


# --- Airline Logo Management ---
MAX_AIRLINE_LOGO_BYTES = 1024 * 1024
ALLOWED_AIRLINE_LOGO_TYPES = {'image/png', 'image/jpeg', 'image/webp', 'image/svg+xml'}


def validate_public_image_url(source_url):
    parsed = urlparse((source_url or '').strip())
    if parsed.scheme not in ('http', 'https') or not parsed.hostname:
        raise ValueError('Logo URL must use HTTP or HTTPS')
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == 'https' else 80))
    except socket.gaierror as e:
        raise ValueError('Logo URL hostname could not be resolved') from e
    for address in addresses:
        address = ipaddress.ip_address(address[4][0])
        if not address.is_global:
            raise ValueError('Logo URL must resolve to a public address')
    return parsed.geturl()


def _import_logo_to_imagekit(source_url, airline_id):
    private_key = os.environ.get('IMAGEKIT_PRIVATE_KEY')
    url_endpoint = os.environ.get('IMAGEKIT_URL_ENDPOINT')
    if not private_key or not url_endpoint:
        return None
    response = requests.post(
        'https://upload.imagekit.io/api/v1/files/upload',
        auth=(private_key, ''),
        data={
            'file': source_url,
            'fileName': f'airline-{airline_id}-{uuid.uuid4().hex}',
            'folder': '/everfly/airlines/',
            'useUniqueFileName': 'true',
        },
        timeout=12,
    )
    response.raise_for_status()
    result = response.json()
    return {'logo_url': result.get('url'), 'logo_file_id': result.get('fileId')}


def _upload_logo_file_to_imagekit(file_storage, airline_id):
    private_key = os.environ.get('IMAGEKIT_PRIVATE_KEY')
    url_endpoint = os.environ.get('IMAGEKIT_URL_ENDPOINT')
    if not private_key or not url_endpoint:
        raise RuntimeError('ImageKit is required for uploaded logos; use a public URL instead')
    if file_storage.mimetype not in ALLOWED_AIRLINE_LOGO_TYPES:
        raise ValueError('Logo file must be PNG, JPEG, WebP, or SVG')
    content = file_storage.stream.read(MAX_AIRLINE_LOGO_BYTES + 1)
    if len(content) > MAX_AIRLINE_LOGO_BYTES:
        raise ValueError('Logo file must be 1 MB or smaller')
    if not content:
        raise ValueError('Logo file is empty')
    response = requests.post(
        'https://upload.imagekit.io/api/v1/files/upload',
        auth=(private_key, ''),
        files={'file': (file_storage.filename or 'airline-logo', content, file_storage.mimetype)},
        data={
            'fileName': f'airline-{airline_id}-{uuid.uuid4().hex}',
            'folder': '/everfly/airlines/',
            'useUniqueFileName': 'true',
        },
        timeout=20,
    )
    response.raise_for_status()
    result = response.json()
    return {'logo_url': result.get('url'), 'logo_file_id': result.get('fileId')}


@app.route('/api/airlines/<int:id>/logo', methods=['POST'])
@login_required
def update_airline_logo(id):
    airline = query_db("SELECT id FROM airlines WHERE id = ? AND user_id = ?", (id, g.user['id']), one=True)
    if not airline:
        return jsonify({'error': 'Not found'}), 404
    upload = request.files.get('file')
    if upload:
        try:
            imported = _upload_logo_file_to_imagekit(upload, id)
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        except RuntimeError as e:
            return jsonify({'error': str(e)}), 503
        except Exception as e:
            print(f"ImageKit logo upload failed: {e}")
            return jsonify({'error': 'ImageKit could not upload this logo'}), 502
        execute_db("UPDATE airlines SET logo_url = ?, logo_source_url = NULL, logo_file_id = ? WHERE id = ? AND user_id = ?",
                   (imported.get('logo_url'), imported.get('logo_file_id'), id, g.user['id']))
        return jsonify(query_db("SELECT * FROM airlines WHERE id = ? AND user_id = ?", (id, g.user['id']), one=True))

    try:
        source_url = validate_public_image_url((request.get_json(silent=True) or {}).get('source_url'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    imported = None
    try:
        imported = _import_logo_to_imagekit(source_url, id)
    except Exception as e:
        print(f"ImageKit logo import failed: {e}")
    logo_url = imported.get('logo_url') if imported else None
    logo_file_id = imported.get('logo_file_id') if imported else None
    execute_db("UPDATE airlines SET logo_url = ?, logo_source_url = ?, logo_file_id = ? WHERE id = ? AND user_id = ?",
               (logo_url, source_url, logo_file_id, id, g.user['id']))
    return jsonify(query_db("SELECT * FROM airlines WHERE id = ? AND user_id = ?", (id, g.user['id']), one=True))


@app.route('/api/airlines/<int:id>/logo', methods=['DELETE'])
@login_required
def delete_airline_logo(id):
    airline = query_db("SELECT id FROM airlines WHERE id = ? AND user_id = ?", (id, g.user['id']), one=True)
    if not airline:
        return jsonify({'error': 'Not found'}), 404
    execute_db("UPDATE airlines SET logo_url = NULL, logo_source_url = NULL, logo_file_id = NULL WHERE id = ? AND user_id = ?",
               (id, g.user['id']))
    return jsonify({'message': 'Logo removed'})

# --- CSV Import Route ---
import os
import io
import csv
from datetime import datetime
import pytz
import airlines_data

def _sync_flight_durations(conn, uid, flight_id):
    """Make the stored durations match the times now on the flight.

    Every path that writes flight times calls this after writing, so durations have a
    single source whichever way the times arrived. Does not commit.
    """
    columns = ('date', 'std', 'sta', 'atd', 'ata', 'duration_scheduled', 'duration_actual',
               'origin_timezone', 'dest_timezone')
    row = conn.execute("""
        SELECT f.date, f.std, f.sta, f.atd, f.ata, f.duration_scheduled, f.duration_actual,
               oa.timezone, da.timezone
        FROM flights f
        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = f.user_id
        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = f.user_id
        WHERE f.id = ? AND f.user_id = ?
    """, (flight_id, uid)).fetchone()
    updates = flight_tracks.duration_updates(dict(zip(columns, row))) if row else {}
    if updates:
        conn.execute(f"UPDATE flights SET {', '.join(f'{field} = ?' for field in updates)} WHERE id = ? AND user_id = ?",
                     (*updates.values(), flight_id, uid))
    return updates


def _sync_airport_flight_durations(conn, uid, airport_id):
    """An airport's timezone changed: recalculate the flights that use it."""
    rows = conn.execute("SELECT id FROM flights WHERE user_id = ? AND (origin_airport_id = ? OR dest_airport_id = ?)",
                        (uid, airport_id, airport_id)).fetchall()
    for row in rows:
        _sync_flight_durations(conn, uid, row[0])


def _utc_text_minutes(start, end):
    """Duration between two AeroAPI timestamps."""
    try:
        return flight_tracks.minutes_between(dateutil.parser.parse(start), dateutil.parser.parse(end))
    except (TypeError, ValueError, OverflowError):
        return None

@app.route('/api/import/<table_name>', methods=['POST'])
@login_required
def import_csv(table_name):
    # Security check for allowed tables
    ALLOWED_TABLES = ['cities', 'airports', 'airlines', 'aircraft_models', 'flights']
    if table_name not in ALLOWED_TABLES:
        return jsonify({'error': 'Invalid table name'}), 400

    if 'file' not in request.files:
        return jsonify({'error': 'No file part'}), 400
    
    file = request.files['file']
    if file.filename == '':
        return jsonify({'error': 'No selected file'}), 400

    try:
        # Read raw bytes
        file_bytes = file.stream.read()
        text_content = ""
        
        # Try decoding with UTF-8 first (including BOM for Excel CSVs)
        try:
            text_content = file_bytes.decode('utf-8-sig')
        except UnicodeDecodeError:
            # Fallback to GB18030 (covers GBK and GB2312) which is common in Chinese Windows
            try:
                text_content = file_bytes.decode('gb18030')
            except UnicodeDecodeError:
                 return jsonify({'error': 'Could not decode file. Please save as UTF-8 or GBK.'}), 400

        stream = io.StringIO(text_content, newline=None)
        csv_input = csv.DictReader(stream)
        
        target_cols = []
        if table_name == 'cities': target_cols = cities_cols
        elif table_name == 'airports': target_cols = airports_cols
        elif table_name == 'airlines': target_cols = airlines_cols
        elif table_name == 'aircraft_models': target_cols = aircraft_cols
        elif table_name == 'flights': target_cols = flights_cols
        
        success_count = 0
        errors = []

        conn = database.get_db()
        
        # Helper for lookups
        def lookup_id(table, col, val):
            if col == 'name' and table == 'cities':
                val = localized_china_city(val)
            if col == 'name' and table == 'airlines':
                val = localized_china_airline_alias(val)
            cur = conn.execute(f"SELECT id FROM {table} WHERE {col} = ? AND user_id = ?", (val, g.user['id']))
            res = cur.fetchone()
            return res[0] if res else None

        # Column Mapping Helpers
        def normalize_key(k):
            return k.strip().lower().replace(' ', '_')

        # Define Aliases per Table to avoid collisions
        # e.g. 'city' means 'name' in Cities table, but 'city_name' in Airports table
        TABLE_ALIASES = {
            'cities': {
                'name': ['name', 'city', 'city_name'],
                'country': ['country', 'nation'],
                'country_code': ['code', 'country_code', 'iso_code'],
                'timezone': ['timezone', 'tz']
            },
            'airports': {
                'name': ['name', 'airport', 'airport_name'],
                'iata_code': ['iata', 'code', 'iata_code'],
                'icao_code': ['icao', 'icao_code'],
                'city_name': ['city', 'city_name'], # Lookup target
                'city_id': ['city_id'],
                'lat': ['lat', 'latitude'],
                'lon': ['lon', 'long', 'longitude'],
                'terminals': ['terminals', 'terminal_list']
            },
            'airlines': {
                'name': ['name', 'airline', 'airline_name'],
                'iata_code': ['iata', 'code', 'iata_code'],
                'icao_code': ['icao', 'icao_code'],
                'frequent_flyer_program': ['ff', 'program', 'frequent_flyer', 'ff_program'],
                'frequent_flyer_id': ['ff_id', 'member_id', 'card_number']
            },
            'aircraft_models': {
                'manufacturer': ['manufacturer', 'make'],
                'model': ['model', 'type', 'aircraft'],
                'series': ['series'],
                'subtype': ['subtype'],
                'generation': ['generation'],
                'engine_type': ['engine'],
                'winglets': ['winglets'],
                'tags_generation': ['tags_generation', 'generation_options', 'gen_ops'],
                'tags_winglets': ['tags_winglets', 'winglet_options', 'wl_ops'],
                'tags_config': ['tags_config', 'config_options', 'conf_ops']
            },
            'flights': {
                'date': ['date', 'day'],
                'flight_number': ['flight', 'flight_number', 'flight_no', 'number'],
                'origin_code': ['origin', 'from', 'origin_code', 'dep'],
                'dest_code': ['destination', 'to', 'dest_code', 'arr'],
                'airline_val': ['airline', 'airline_name', 'carrier'], # Lookup
                'aircraft_val': ['aircraft', 'type', 'aircraft_model', 'equipment'], # Lookup
                'std': ['std', 'dep_time_scheduled', 'dep_time', 'scheduled_dep', 'departure'],
                'atd': ['atd', 'dep_time_actual', 'actual_dep'],
                'sta': ['sta', 'arr_time_scheduled', 'arr_time', 'scheduled_arr', 'arrival'],
                'ata': ['ata', 'arr_time_actual', 'actual_arr'],
                'seat_number': ['seat', 'seat_no'],
                'flight_class': ['class', 'cabin'],
                'seat_type': ['seat_type', 'window/aisle'],
                'note': ['note', 'notes', 'comment'],
                'origin_terminal': ['origin_terminal', 'from_terminal', 'dep_terminal'],
                'dest_terminal': ['dest_terminal', 'to_terminal', 'arr_terminal'],
                'registration': ['registration', 'reg', 'tail_number', 'aircraft_registration'],
                'distance': ['distance', 'dist', 'mileage'],
                'duration_scheduled': ['duration_scheduled', 'sched_duration', 'flight_time_scheduled'],
                'duration_actual': ['duration_actual', 'actual_duration', 'flight_time_actual'],
                'tag_generation': ['tag_generation', 'selected_gen', 'generation'],
                'tag_winglets': ['tag_winglets', 'selected_winglets', 'winglets'],
                'tag_config': ['tag_config', 'selected_config', 'config']
            }
        }
        
        # Get specific aliases for this table (fallback to empty dict if not defined, though they strictly are)
        current_aliases = TABLE_ALIASES.get(table_name, {})

        for i, row in enumerate(csv_input):
            # 1. Normalize Row Keys
            normalized_row = {}
            for k, v in row.items():
                norm_k = normalize_key(k)
                mapped_key = norm_k # default
                
                # Check against specific table aliases
                for db_col, aliases in current_aliases.items():
                   if norm_k in aliases:
                       mapped_key = db_col
                       break
                
                normalized_row[mapped_key] = v.strip()

            # 2. Auto-Linking Logic
            # Lookup Helpers
            if table_name == 'airports':
                # Smart Fetch from IATA
                iata = normalized_row.get('iata_code')
                if iata and len(iata) == 3:
                    # If name or lat/lon missing, try to fetch from airportsdata
                    if not normalized_row.get('name') or not normalized_row.get('lat') or not normalized_row.get('icao_code'):
                        ad_data = airportsdata.load('IATA')
                        info = ad_data.get(iata.upper())
                        if info:
                            localized = localized_china_airport(info, iata=iata)
                            if not normalized_row.get('name'):
                                normalized_row['name'] = localized['airport'] if localized else info.get('name')
                            if not normalized_row.get('icao_code'): normalized_row['icao_code'] = info.get('icao')
                            if not normalized_row.get('lat'): normalized_row['lat'] = info.get('lat')
                            if not normalized_row.get('lon'): normalized_row['lon'] = info.get('lon')
                            # City logic: if city_id missing, use info.get('city') etc
                            if 'city_id' not in normalized_row:
                                city_name = localized['city'] if localized else info.get('city')
                                country_code = info.get('country')
                                if city_name:
                                    # Reuse logic from _update_airport_logic if possible, or just look up
                                    cur_c = conn.execute("SELECT id FROM cities WHERE name = ? AND (country_code = ? OR (? IN ('CN','HK','MO','TW') AND country_code IN ('CN','HK','MO','TW'))) AND user_id = ?", (city_name, country_code, country_code, g.user['id']))
                                    res_c = cur_c.fetchone()
                                    if res_c: normalized_row['city_id'] = res_c[0]
                                    else:
                                        # Create basic city
                                        cur_ins = conn.execute(
                                            "INSERT INTO cities (user_id, name, country, country_code, timezone, continent) VALUES (?, ?, ?, ?, ?, ?)",
                                            (
                                                g.user['id'], city_name,
                                                localized['country'] if localized else country_code,
                                                country_code, info.get('tz'),
                                                continent_from_country_code(country_code),
                                            ),
                                        )
                                        normalized_row['city_id'] = cur_ins.lastrowid

                # Manual Autolink City (Fallback if not fetched above)
                if 'city_id' not in normalized_row:
                    cname = normalized_row.get('city') or normalized_row.get('city_name')
                    if cname:
                        cid = lookup_id('cities', 'name', cname)
                        if cid: normalized_row['city_id'] = cid
                        else: errors.append(f"Row {i+1}: City '{cname}' not found.")
                        if not cid: continue 

            if table_name == 'aircraft_models':
                if 'name' not in normalized_row or not normalized_row['name']:
                    # Auto-generate name: Model-Subtype (if exists) else Model-Series
                    model = normalized_row.get('model', '')
                    series = normalized_row.get('series', '')
                    subtype = normalized_row.get('subtype', '')
                    
                    if subtype:
                        normalized_row['name'] = f"{model}-{subtype}"
                    else:
                        normalized_row['name'] = f"{model}-{series}"

            if table_name == 'cities':
                derived_continent = continent_from_country_code(normalized_row.get('country_code'))
                if derived_continent:
                    normalized_row['continent'] = derived_continent

            if table_name == 'flights':
                # Origin
                if 'origin_airport_id' not in normalized_row:
                    code = normalized_row.get('origin_code') or normalized_row.get('iata_code') # fallback
                    if code:
                        aid = lookup_id('airports', 'iata_code', code)
                        if aid: normalized_row['origin_airport_id'] = aid
                        else: errors.append(f"Row {i+1}: Origin '{code}' not found."); continue

                # Dest
                if 'dest_airport_id' not in normalized_row:
                    code = normalized_row.get('dest_code')
                    if code:
                        aid = lookup_id('airports', 'iata_code', code)
                        if aid: normalized_row['dest_airport_id'] = aid
                        else: errors.append(f"Row {i+1}: Dest '{code}' not found."); continue

                # Airline
                if 'airline_id' not in normalized_row:
                    val = normalized_row.get('airline_val')
                    if val:
                        # Try IATA then ICAO then Name
                        aid = lookup_id('airlines', 'iata_code', val) or \
                              lookup_id('airlines', 'icao_code', val) or \
                              lookup_id('airlines', 'name', val)
                        if aid: normalized_row['airline_id'] = aid
                        else: errors.append(f"Row {i+1}: Airline '{val}' not found."); continue

                # Aircraft
                if 'aircraft_model_id' not in normalized_row:
                    val = normalized_row.get('aircraft_val')
                    if val:
                        # Try Exact Name Match (Preferred), then Model
                        aid = lookup_id('aircraft_models', 'name', val)
                        if not aid:
                            aid = lookup_id('aircraft_models', 'model', val)
                        
                        if aid: normalized_row['aircraft_model_id'] = aid
                        else: errors.append(f"Row {i+1}: Aircraft '{val}' not found."); continue
                
                # Auto-Calculate Durations & TZ Conversion
                std = normalized_row.get('std')
                sta = normalized_row.get('sta')
                atd = normalized_row.get('atd')
                ata = normalized_row.get('ata')
                origin_id = normalized_row.get('origin_airport_id')
                dest_id = normalized_row.get('dest_airport_id')

                # Helper to convert to Airport Local Time if TZ info is present
                def convert_to_local(dt_str, airport_id):
                    if not dt_str or not airport_id: return dt_str
                    try:
                         # 1. Parse string to datetime (dateutil is best but using basic first)
                        dt = None
                        # Trying flexible parsing with dateutil if available, else basic
                        from dateutil import parser
                        dt = parser.parse(dt_str)
                        
                        # 2. If naive, assume it's already local, return formatted
                        if dt.tzinfo is None:
                            return dt.strftime('%Y-%m-%d %H:%M')
                        
                        # 3. If aware, find airport timezone
                        # Need efficient lookup. Cache? Doing per-row for now as volume is low.
                        cur_tz = conn.execute('''
                            SELECT c.timezone FROM airports a 
                            JOIN cities c ON a.city_id = c.id 
                            WHERE a.id = ?
                        ''', (airport_id,))
                        row_tz = cur_tz.fetchone()
                        if row_tz and row_tz[0]:
                            target_tz = pytz.timezone(row_tz[0])
                            dt_local = dt.astimezone(target_tz)
                            return dt_local.strftime('%Y-%m-%d %H:%M') # Return naive string
                        else:
                            # No airport TZ found, fallback to UTC or keep as is? 
                            # If we can't convert, keeping original might be safer or strip tz
                            return dt.replace(tzinfo=None).strftime('%Y-%m-%d %H:%M')
                    except Exception as e:
                        print(f"Time parse error: {e}")
                        return dt_str # Return original on failure

                # Convert input times to correct local times if they have TZ info
                if origin_id:
                    if std: normalized_row['std'] = convert_to_local(std, origin_id)
                    if atd: normalized_row['atd'] = convert_to_local(atd, origin_id)
                if dest_id:
                    if sta: normalized_row['sta'] = convert_to_local(sta, dest_id)
                    if ata: normalized_row['ata'] = convert_to_local(ata, dest_id)
                
                # Fetch new values after conversion for duration calc
                std = normalized_row.get('std')
                sta = normalized_row.get('sta')
                atd = normalized_row.get('atd')
                ata = normalized_row.get('ata')

                # Auto-fill Date if missing
                if 'date' not in normalized_row or not normalized_row['date']:
                    # Try to get date from STD, then ATD
                    ref_time = std if std else atd
                    if ref_time:
                         try:
                             # format is YYYY-MM-DD HH:MM
                             normalized_row['date'] = ref_time.split(' ')[0]
                         except:
                             pass

            # 3. Prepare Final Data
            valid_data = normalize_entity_names(table_name, {k: v for k, v in normalized_row.items() if k in target_cols})
            
            if not valid_data:
                continue

            valid_data['user_id'] = g.user['id']

            cols = ', '.join(valid_data.keys())
            placeholders = ', '.join(['?'] * len(valid_data))
            values = list(valid_data.values())

            try:
                validate_tenant_relationships(conn, table_name, valid_data, g.user['id'])
                cur = conn.execute(f"INSERT INTO {table_name} ({cols}) VALUES ({placeholders})", values)
                if table_name == 'flights':
                    _sync_flight_durations(conn, g.user['id'], cur.lastrowid)
                success_count += 1
            except Exception as e:
                errors.append(f"Row {i+1}: {str(e)}")
        
        conn.commit()
        conn.close()
        
        return jsonify({'message': f'Imported {success_count} rows', 'errors': errors})

    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/api/clear/<table_name>', methods=['DELETE'])
@login_required
def clear_table(table_name):
    ALLOWED_TABLES = ['cities', 'airports', 'airlines', 'aircraft_models', 'flights']
    if table_name not in ALLOWED_TABLES:
        return jsonify({'error': 'Invalid table name'}), 400
    
    try:
        conn = database.get_db()
        conn.execute(f"DELETE FROM {table_name} WHERE user_id = ?", (g.user['id'],))
        conn.commit()
        return jsonify({'message': f'{table_name} cleared'})
    except Exception as e:
        return safe_jsonify_error(e)


# --- Automation Logic ---
import airportsdata
import pycountry

def _update_city_fields_logic(city_id, conn, uid, info_country_code=None, info_timezone=None):
    """Helper to fill in missing fields for a city."""
    import pycountry
    import airportsdata

    cur = conn.execute("SELECT name, country, country_code, timezone, continent FROM cities WHERE id = ? AND user_id = ?", (city_id, uid))
    row = cur.fetchone()
    if not row:
        return False, "City not found"
        
    city_name, country, country_code, timezone, continent = row
    
    new_country = country
    new_country_code = country_code
    new_timezone = timezone
    new_continent = continent

    localized_country = chinese_country_name(new_country_code or info_country_code)
    if localized_country:
        new_country = localized_country
    
    # 1. Resolve country and country_code if one is missing
    if not new_country_code and new_country:
        try:
            countries = pycountry.countries.search_fuzzy(new_country)
            if countries:
                new_country_code = countries[0].alpha_2
                new_country = countries[0].name
        except Exception:
            pass
    elif not new_country and new_country_code:
        try:
            c_obj = pycountry.countries.get(alpha_2=new_country_code.upper())
            if not c_obj:
                c_obj = pycountry.countries.get(alpha_3=new_country_code.upper())
            if c_obj:
                new_country = c_obj.name
                new_country_code = c_obj.alpha_2
        except Exception:
            pass
            
    # Fallback to info_country_code if still missing country_code
    if not new_country_code and info_country_code:
        new_country_code = info_country_code
        try:
            c_obj = pycountry.countries.get(alpha_2=new_country_code.upper())
            if c_obj:
                new_country = c_obj.name
        except Exception:
            pass

    # 2. Resolve timezone if missing
    if not new_timezone:
        if info_timezone:
            new_timezone = info_timezone
        elif city_name and new_country_code:
            try:
                ad = airportsdata.load('ICAO')
                for ap in ad.values():
                    if ap.get('city', '').lower() == city_name.lower() and ap.get('country', '').lower() == new_country_code.lower():
                        if ap.get('tz'):
                            new_timezone = ap.get('tz')
                            break
                if not new_timezone:
                    ad_iata = airportsdata.load('IATA')
                    for ap in ad_iata.values():
                        if ap.get('city', '').lower() == city_name.lower() and ap.get('country', '').lower() == new_country_code.lower():
                            if ap.get('tz'):
                                new_timezone = ap.get('tz')
                                break
            except Exception:
                pass
                
    # 3. Resolve continent from ISO country code. IANA timezone prefixes are
    # timezone regions, not a reliable continent taxonomy.
    derived_continent = continent_from_country_code(new_country_code)
    if derived_continent:
        new_continent = derived_continent
        
    # Write back any empty fields
    updates = []
    params = []
    
    if new_country and country != new_country:
        updates.append("country = ?")
        params.append(new_country)
    if (not country_code or country_code.strip() == "") and new_country_code:
        updates.append("country_code = ?")
        params.append(new_country_code)
    if (not timezone or timezone.strip() == "") and new_timezone:
        updates.append("timezone = ?")
        params.append(new_timezone)
    if new_continent and continent != new_continent:
        updates.append("continent = ?")
        params.append(new_continent)
        
    if updates:
        params.extend([city_id, uid])
        conn.execute(f"UPDATE cities SET {', '.join(updates)} WHERE id = ? AND user_id = ?", params)
        return True, f"Updated fields: {', '.join([u.split(' =')[0] for u in updates])}"
        
    return True, "No empty fields need updating"


def _update_airport_logic(id, conn):
    """Helper to update single airport with robust matching and cross-validation."""
    import airportsdata
    import pycountry

    uid = g.user['id']
    cur = conn.execute("SELECT id, name, iata_code, icao_code, city_id, lat, lon, timezone FROM airports WHERE id = ? AND user_id = ?", (id, uid))
    row = cur.fetchone()
    if not row:
        return False, "Airport not found"
        
    db_name, db_iata, db_icao, db_city_id, db_lat, db_lon, db_tz = row[1], row[2], row[3], row[4], row[5], row[6], row[7]
    
    info = None
    
    # 1. Look up standard airport data and cross-validate if both IATA and ICAO are present
    if db_icao and db_iata:
        ad_icao = airportsdata.load('ICAO')
        ad_iata = airportsdata.load('IATA')
        
        info_icao = ad_icao.get(db_icao.upper())
        info_iata = ad_iata.get(db_iata.upper())
        
        if info_icao and info_iata:
            # Check for mismatch
            if info_icao.get('iata', '').upper() != db_iata.upper() or info_iata.get('icao', '').upper() != db_icao.upper():
                return False, f"IATA / ICAO mismatch: database has IATA={db_iata}/ICAO={db_icao}, but the reference library maps ICAO={db_icao} to IATA={info_icao.get('iata')}，IATA={db_iata} to ICAO={info_iata.get('icao')}"
            info = info_icao
        elif info_icao:
            if info_icao.get('iata', '').upper() != db_iata.upper():
                return False, f"IATA / ICAO mismatch: database has IATA={db_iata}/ICAO={db_icao}, but the reference library maps ICAO={db_icao} to IATA={info_icao.get('iata')}"
            info = info_icao
        elif info_iata:
            if info_iata.get('icao', '').upper() != db_icao.upper():
                return False, f"IATA / ICAO mismatch: database has IATA={db_iata}/ICAO={db_icao}, but the reference library maps IATA={db_iata} to ICAO={info_iata.get('icao')}"
            info = info_iata
        else:
            return False, "No matching IATA or ICAO airport found in the reference library"
    elif db_icao:
        ad_icao = airportsdata.load('ICAO')
        info = ad_icao.get(db_icao.upper())
        if not info:
            return False, f"Reference library has no airport for ICAO={db_icao}"
    elif db_iata:
        ad_iata = airportsdata.load('IATA')
        info = ad_iata.get(db_iata.upper())
        if not info:
            return False, f"Reference library has no airport for IATA={db_iata}"
    else:
        return False, "IATA and ICAO codes are both empty; cannot look up airport"

    # 2. Process City mapping and cascading updates
    localized = localized_china_airport(info, iata=info.get('iata') or db_iata, icao=info.get('icao') or db_icao)
    city_name = localized['city'] if localized else info.get('city')
    country_code = info.get('country') # 2-letter country code
    tz = info.get('tz')
    
    city_id = db_city_id
    
    if city_name:
        # Match city by name and user_id
        cur = conn.execute("SELECT id FROM cities WHERE name = ? AND user_id = ?", (city_name, uid))
        city_row = cur.fetchone()
        
        if city_row:
            city_id = city_row[0]
        else:
            # Create new city
            country_name = localized['country'] if localized else country_code
            try:
                c_obj = pycountry.countries.get(alpha_2=country_code.upper())
                if c_obj and not localized:
                    country_name = c_obj.name
            except Exception:
                pass
                
            cur_insert = conn.execute(
                "INSERT INTO cities (user_id, name, country, country_code, timezone, continent) VALUES (?, ?, ?, ?, ?, ?)",
                (uid, city_name, country_name, country_code, tz, continent_from_country_code(country_code))
            )
            city_id = cur_insert.lastrowid
            
        # Update any empty fields in the city record (cascading update)
        _update_city_fields_logic(city_id, conn, uid, info_country_code=country_code, info_timezone=tz)

    # 3. Update empty fields in the airport record
    updates = []
    params = []
    
    localized_airport_name = localized['airport'] if localized else None
    if localized_airport_name and db_name != localized_airport_name:
        updates.append("name = ?")
        params.append(localized_airport_name)
    elif (not db_name or db_name.strip() == "") and info.get('name'):
        updates.append("name = ?")
        params.append(clean_airport_name(info['name']))
    if (not db_iata or db_iata.strip() == "") and info.get('iata'):
        updates.append("iata_code = ?")
        params.append(info['iata'])
    if (not db_icao or db_icao.strip() == "") and info.get('icao'):
        updates.append("icao_code = ?")
        params.append(info['icao'])
    if db_lat is None and info.get('lat') is not None:
        updates.append("lat = ?")
        params.append(info['lat'])
    if db_lon is None and info.get('lon') is not None:
        updates.append("lon = ?")
        params.append(info['lon'])
    if (not db_tz or db_tz.strip() == "") and info.get('tz'):
        updates.append("timezone = ?")
        params.append(info['tz'])
    if city_id and (not db_city_id or (localized and db_city_id != city_id)):
        updates.append("city_id = ?")
        params.append(city_id)
        
    if updates:
        params.extend([id, uid])
        conn.execute(f"UPDATE airports SET {', '.join(updates)} WHERE id = ? AND user_id = ?", params)
        return True, [u.split(" =")[0].strip() for u in updates]
        
    return True, []


# --- API Routes for Automation ---
@app.route('/api/airports/<int:id>/update', methods=['POST'])
@login_required
def update_airport(id):
    try:
        conn = database.get_db()
        success, res = _update_airport_logic(id, conn)
        conn.commit()
        if success: return jsonify({'message': 'Updated', 'fields': res})
        else: return jsonify({'error': res}), 400
    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/api/airports/batch_update', methods=['POST'])
@login_required
def batch_update_airports():
    try:
        conn = database.get_db()
        cur = conn.execute("SELECT id FROM airports WHERE ((icao_code IS NULL OR icao_code = '') OR city_id IS NULL) AND user_id = ?", (g.user['id'],))
        ids = [row[0] for row in cur.fetchall()]
        
        count = 0
        for aid in ids:
            success, _ = _update_airport_logic(aid, conn)
            if success: count += 1
            
        conn.commit()
        return jsonify({'message': f'Processed {len(ids)} airports, Updated {count}.'})
    except Exception as e:
        return safe_jsonify_error(e)

def _update_airline_logic(id, conn):
    """Helper to update single airline IATA from ICAO if possible."""
    import airlines_data
    uid = g.user['id']
    cur = conn.execute("SELECT icao_code, iata_code FROM airlines WHERE id = ? AND user_id = ?", (id, uid))
    row = cur.fetchone()
    if not row or not row[0]: return False, "No ICAO code"
    icao, iata = row
    
    # Only complete if IATA code is empty/missing
    if iata and iata.strip():
        return True, "IATA already exists"
        
    icao = icao.upper()
    idata = airlines_data.AIRLINES_ICAO_TO_IATA.get(icao)
    if idata:
        conn.execute("UPDATE airlines SET iata_code = ? WHERE id = ? AND user_id = ?", (idata, id, uid))
        return True, "Updated"
    
    return False, "ICAO code not found in database"

@app.route('/api/airlines/<int:id>/update', methods=['POST'])
@login_required
def update_airline(id):
    try:
        conn = database.get_db()
        success, res = _update_airline_logic(id, conn)
        conn.commit()
        if success: return jsonify({'message': res})
        else: return jsonify({'error': res}), 400
    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/api/airlines/batch_update', methods=['POST'])
@login_required
def batch_update_airlines():
    try:
        conn = database.get_db()
        # Select ALL airlines with an ICAO code to allow correcting wrong IATA codes
        cur = conn.execute("SELECT id FROM airlines WHERE icao_code IS NOT NULL AND icao_code != '' AND user_id = ?", (g.user['id'],))
        ids = [row[0] for row in cur.fetchall()]
        
        count = 0
        for aid in ids:
            # logic already does a lookup and update if found
            success, _ = _update_airline_logic(aid, conn)
            if success: count += 1
            
        conn.commit()
        return jsonify({'message': f'Processed {len(ids)} airlines, Updated {count}.'})
    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/api/cities/<int:id>/update', methods=['POST'])
@login_required
def update_city(id):
    try:
        conn = database.get_db()
        success, res = _update_city_fields_logic(id, conn, g.user['id'])
        conn.commit()
        if success: return jsonify({'message': res})
        else: return jsonify({'error': res}), 400
    except Exception as e:
        return safe_jsonify_error(e)

@app.route('/api/cities/batch_update', methods=['POST'])
@login_required
def batch_update_cities():
    try:
        conn = database.get_db()
        # Find cities that have at least one empty metadata field
        cur = conn.execute("SELECT id FROM cities WHERE (country_code IS NULL OR country_code = '' OR country IS NULL OR country = '' OR timezone IS NULL OR timezone = '' OR continent IS NULL OR continent = '') AND user_id = ?", (g.user['id'],))
        ids = [row[0] for row in cur.fetchall()]
        
        count = 0
        for cid in ids:
            success, _ = _update_city_fields_logic(cid, conn, g.user['id'])
            if success: count += 1
                
        conn.commit()
        return jsonify({'message': f'Processed {len(ids)} cities, Updated {count}.'})
    except Exception as e:
        return safe_jsonify_error(e)

# --- FlightAware AeroAPI Integration ---

def fetch_aeroapi_data(ident, start_str, end_str):
    url = f"https://aeroapi.flightaware.com/aeroapi/flights/{ident}"
    headers = {"x-apikey": _get_user_api_key()}
    params = {
        "start": start_str,
        "end": end_str,
        "max_pages": 1
    }
    
    try:
        response = requests.get(url, headers=headers, params=params, timeout=8)
    except Exception as e:
        raise ValueError(f"Connection Error: {e}")

    if response.status_code == 400:
        try:
            err = response.json()
            if 'too far in the past' in err.get('detail', ''):
                raise ValueError("Date exceeding API plan limit (10 days)")
            raise ValueError(f"API Error: {err.get('detail', 'Bad Request')}")
        except ValueError as ve:
            raise ve
        except:
            raise ValueError(f"API Error 400: {response.text}")
            
    if response.status_code != 200:
        raise ValueError(f"API Status {response.status_code}")

    data = response.json()
    return data.get('flights', [])

def _parse_ident_airline_flightnum(ident):
    """Split an IATA-style ident (e.g. 'FR37', 'U28844') into (airline_code, flight_number)."""
    m = re.match(r'^([A-Za-z0-9]{2})0*([0-9]+)$', (ident or '').strip().upper())
    if not m:
        return None, None
    return m.group(1), m.group(2)

def fetch_aeroapi_schedule(airline_code, flight_number, date_str):
    """
    GET /schedules/{start}/{end}: published airline schedules, up to 1 year ahead and
    3 months in the past. Unlike /flights/{ident}, it is not limited to a 2-day future window.
    """
    target_date = dateutil.parser.parse(date_str).date()
    # Schedule timestamps are UTC. Query a wider window, then select by the
    # departure airport's local calendar date to avoid Asia/UTC day shifts.
    date_start = (target_date - timedelta(days=1)).isoformat()
    date_end = (target_date + timedelta(days=1)).isoformat()
    url = f"https://aeroapi.flightaware.com/aeroapi/schedules/{date_start}/{date_end}"
    headers = {"x-apikey": _get_user_api_key()}
    params = {"airline": airline_code, "flight_number": flight_number, "max_pages": 1}

    try:
        response = requests.get(url, headers=headers, params=params, timeout=8)
    except Exception as e:
        raise ValueError(f"Connection Error: {e}")

    if response.status_code != 200:
        try:
            err = response.json()
            raise ValueError(f"API Error: {err.get('detail', 'Bad Request')}")
        except ValueError as ve:
            raise ve
        except Exception:
            raise ValueError(f"API Status {response.status_code}")

    data = response.json()
    return data.get('scheduled', [])

def to_local_str(utc_str, tz_name):
    if not utc_str:
        return None
    try:
        dt_utc = dateutil.parser.parse(utc_str)
        if tz_name:
            try:
                tz = pytz.timezone(tz_name)
                dt_local = dt_utc.astimezone(tz)
                return dt_local.strftime('%Y-%m-%d %H:%M:%S')
            except Exception:
                return dt_utc.strftime('%Y-%m-%d %H:%M:%S')
        return dt_utc.strftime('%Y-%m-%d %H:%M:%S')
    except Exception:
        return utc_str

def _timezone_or_utc(tz_name):
    try:
        return pytz.timezone(tz_name) if tz_name else pytz.utc
    except pytz.UnknownTimeZoneError:
        return pytz.utc

def _as_utc(dt):
    if dt.tzinfo is None:
        return pytz.utc.localize(dt)
    return dt.astimezone(pytz.utc)

def calculate_preflight_aeroapi_run_at(f_date):
    departure_date = dateutil.parser.parse(f_date).date()
    earliest_worldwide_midnight_utc = pytz.utc.localize(
        datetime.combine(departure_date, time.min) - timedelta(hours=14)
    )
    return earliest_worldwide_midnight_utc - timedelta(minutes=30)

def build_aeroapi_unknown_timezone_window(f_date, now_utc=None):
    departure_date = dateutil.parser.parse(f_date).date()
    start_utc = pytz.utc.localize(datetime.combine(departure_date, time.min) - timedelta(hours=14))
    end_utc = pytz.utc.localize(datetime.combine(departure_date + timedelta(days=1), time.min) + timedelta(hours=12))

    now_utc = _as_utc(now_utc or datetime.now(pytz.utc))
    future_limit = now_utc + timedelta(days=2)
    if end_utc > future_limit:
        end_utc = future_limit
    if end_utc <= start_utc:
        raise ValueError("Flight date exceeds AeroAPI future limit")

    return (
        start_utc.strftime('%Y-%m-%dT%H:%M:%SZ'),
        end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
    )

def next_post_arrival_retry_at(base_utc, attempt_count):
    base_utc = _as_utc(base_utc)
    delay_hours = 1 if attempt_count <= 1 else 2 if attempt_count == 2 else 4
    return base_utc + timedelta(hours=delay_hours)

def calculate_post_arrival_aeroapi_run_at(arrival_time, dest_tz_name):
    arrival_dt = dateutil.parser.parse(arrival_time)
    if arrival_dt.tzinfo is None:
        dest_tz = _timezone_or_utc(dest_tz_name)
        arrival_dt = dest_tz.localize(arrival_dt)
    return arrival_dt.astimezone(pytz.utc) + timedelta(hours=1)

def build_aeroapi_job_specs(flight):
    f_date = flight.get('date')
    flight_id = flight.get('id')
    user_id = flight.get('user_id')
    if not f_date or not flight_id or not user_id:
        return []

    specs = [{
        'flight_id': flight_id,
        'user_id': user_id,
        'job_type': 'preflight_fill',
        'run_at_utc': calculate_preflight_aeroapi_run_at(f_date),
    }]

    arrival_time = flight.get('sta') or flight.get('arr_time_scheduled')
    if arrival_time:
        specs.append({
            'flight_id': flight_id,
            'user_id': user_id,
            'job_type': 'post_arrival_fill',
            'run_at_utc': calculate_post_arrival_aeroapi_run_at(arrival_time, flight.get('dest_timezone')),
        })

    return specs

def _mysql_datetime(dt):
    return _as_utc(dt).strftime('%Y-%m-%d %H:%M:%S')

def _load_flight_for_aeroapi_jobs(conn, uid, flight_id):
    row = conn.execute("""
        SELECT f.id, f.user_id, f.date, f.sta, f.arr_time_scheduled, a.timezone
        FROM flights f
        LEFT JOIN airports a ON f.dest_airport_id = a.id AND a.user_id = f.user_id
        WHERE f.id = ? AND f.user_id = ?
    """, (flight_id, uid)).fetchone()
    if not row:
        return None
    return {
        'id': row[0],
        'user_id': row[1],
        'date': row[2],
        'sta': row[3],
        'arr_time_scheduled': row[4],
        'dest_timezone': row[5],
    }

def schedule_flight_aeroapi_jobs(conn, uid, flight_id):
    flight = _load_flight_for_aeroapi_jobs(conn, uid, flight_id)
    if not flight:
        return 0

    try:
        flight_date = dateutil.parser.parse(flight['date']).date()
    except Exception:
        return 0
    if flight_date < datetime.now(pytz.utc).date():
        return 0

    specs = build_aeroapi_job_specs(flight)
    for spec in specs:
        _upsert_aeroapi_job(conn, spec)
    return len(specs)


def _upsert_aeroapi_job(conn, spec):
    # Schedule changes must never reset backoff, reopen a finished job or
    # silently clear an error that requires manual intervention.
    conn.execute("""
        INSERT INTO flight_aeroapi_jobs (user_id, flight_id, job_type, run_at_utc)
        VALUES (?, ?, ?, ?)
        ON DUPLICATE KEY UPDATE
            run_at_utc = IF(status = 'pending', VALUES(run_at_utc), run_at_utc)
    """, (spec['user_id'], spec['flight_id'], spec['job_type'], _mysql_datetime(spec['run_at_utc'])))


def reconcile_aeroapi_jobs(conn, now_utc):
    """Repair missing or stale schedules without contacting AeroAPI."""
    # Include long overnight flights whose departure date has already passed.
    cutoff = (now_utc.date() - timedelta(days=2)).isoformat()
    rows = conn.execute("""
        SELECT f.id, f.user_id, f.date, f.sta, f.arr_time_scheduled, a.timezone,
               pre.status, pre.run_at_utc, post.status, post.run_at_utc, f.atd, f.dep_time_actual
        FROM flights f
        LEFT JOIN airports a ON a.id = f.dest_airport_id AND a.user_id = f.user_id
        LEFT JOIN flight_aeroapi_jobs pre ON pre.flight_id = f.id AND pre.user_id = f.user_id
            AND pre.job_type = 'preflight_fill'
        LEFT JOIN flight_aeroapi_jobs post ON post.flight_id = f.id AND post.user_id = f.user_id
            AND post.job_type = 'post_arrival_fill'
        WHERE f.date >= ? AND COALESCE(NULLIF(f.ata, ''), f.arr_time_actual, '') = ''
    """, (cutoff,)).fetchall()
    changed = 0
    for fid, uid, date, sta, legacy_sta, tz, pre, pre_at, post, post_at, atd, legacy_atd in rows:
        try:
            specs = build_aeroapi_job_specs(dict(id=fid, user_id=uid, date=date, sta=sta,
                                                arr_time_scheduled=legacy_sta, dest_timezone=tz))
        except (ValueError, TypeError, OverflowError):
            app.logger.warning("Invalid schedule for flight %s", fid)
            continue
        for spec in specs:
            if spec['job_type'] == 'preflight_fill':
                if atd or legacy_atd or date < now_utc.date().isoformat():
                    continue
                if len(specs) > 1 and specs[1]['run_at_utc'] <= now_utc:
                    continue
                status, current = pre, pre_at
            else:
                # Do not start paid lookups for historical imports.
                if not pre and spec['run_at_utc'] < now_utc:
                    continue
                status, current = post, post_at
            if status not in (None, 'pending') or str(current) == _mysql_datetime(spec['run_at_utc']):
                continue
            _upsert_aeroapi_job(conn, spec)
            changed += 1
    return changed


def safely_schedule_flight_aeroapi_jobs(conn, uid, flight_id):
    try:
        scheduled = schedule_flight_aeroapi_jobs(conn, uid, flight_id)
        conn.commit()
        return scheduled
    except Exception as e:
        print(f"schedule_flight_aeroapi_jobs error for flight {flight_id}: {e}")
        try:
            conn.rollback()
        except Exception:
            pass
        return 0

def _safely_auto_update_new_flight(flight_id):
    """
    Best-effort AeroAPI/schedules auto-fill right after a flight is created (manual entry
    or everInbox import), so the record doesn't sit empty until the preflight job or a
    manual button click. Never raises -- a failure here must not break record creation.
    """
    try:
        update_single_flight_from_aeroapi(flight_id, force=False)
        database.get_db().commit()
        # Initial scheduling often ran before the first STA was known.
        safely_schedule_flight_aeroapi_jobs(database.get_db(), g.user['id'], flight_id)
    except Exception as e:
        print(f"auto aeroapi update error for new flight {flight_id}: {e}")
        try:
            database.get_db().rollback()
        except Exception:
            pass

def build_aeroapi_departure_day_window(f_date, origin_tz_name, now_utc=None):
    origin_tz = _timezone_or_utc(origin_tz_name)
    departure_date = dateutil.parser.parse(f_date).date()
    local_start = origin_tz.localize(datetime.combine(departure_date, time.min))
    local_end = local_start + timedelta(days=1)

    start_utc = local_start.astimezone(pytz.utc)
    end_utc = local_end.astimezone(pytz.utc)

    now_utc = _as_utc(now_utc or datetime.now(pytz.utc))
    future_limit = now_utc + timedelta(days=2)
    if end_utc > future_limit:
        end_utc = future_limit
    if end_utc <= start_utc:
        raise ValueError("Flight date exceeds AeroAPI future limit")

    return (
        start_utc.strftime('%Y-%m-%dT%H:%M:%SZ'),
        end_utc.strftime('%Y-%m-%dT%H:%M:%SZ')
    )

def flight_matches_departure_local_date(api_flight, target_date_str, origin_tz_name):
    t_str = api_flight.get('scheduled_out') or api_flight.get('actual_out')
    if not t_str:
        return False

    target_date = dateutil.parser.parse(target_date_str).date()
    departure_utc = _as_utc(dateutil.parser.parse(t_str))
    candidate_tz_name = origin_tz_name or (api_flight.get('origin') or {}).get('timezone')
    if candidate_tz_name:
        origin_tz = _timezone_or_utc(candidate_tz_name)
        return departure_utc.astimezone(origin_tz).date() == target_date

    start_utc = pytz.utc.localize(datetime.combine(target_date, time.min) - timedelta(hours=14))
    end_utc = pytz.utc.localize(datetime.combine(target_date + timedelta(days=1), time.min) + timedelta(hours=12))
    return start_utc <= departure_utc < end_utc

def _airport_code_set(airport):
    if not airport:
        return set()

    codes = set()
    for key in ('code', 'code_iata', 'code_icao', 'iata_code', 'icao_code'):
        value = airport.get(key)
        if value:
            codes.add(str(value).upper())
    return codes

def _candidate_matches_route(api_flight, origin_codes, dest_codes):
    if not origin_codes or not dest_codes:
        return False

    candidate_origin = _airport_code_set(api_flight.get('origin'))
    candidate_dest = _airport_code_set(api_flight.get('destination'))
    return bool(candidate_origin & origin_codes) and bool(candidate_dest & dest_codes)

def summarize_aeroapi_candidate(index, api_flight):
    origin = api_flight.get('origin') or {}
    dest = api_flight.get('destination') or {}
    return {
        'index': index,
        'ident': api_flight.get('ident'),
        'ident_iata': api_flight.get('ident_iata'),
        'ident_icao': api_flight.get('ident_icao'),
        'operator': api_flight.get('operator'),
        'scheduled_out': api_flight.get('scheduled_out'),
        'actual_out': api_flight.get('actual_out'),
        'scheduled_in': api_flight.get('scheduled_in'),
        'actual_in': api_flight.get('actual_in'),
        'origin_code': origin.get('code'),
        'origin_iata': origin.get('code_iata'),
        'destination_code': dest.get('code'),
        'destination_iata': dest.get('code_iata'),
        'registration': api_flight.get('registration'),
        'route_distance': api_flight.get('route_distance'),
        'terminal_origin': _format_aeroapi_terminal(api_flight.get('terminal_origin')),
        'terminal_destination': _format_aeroapi_terminal(api_flight.get('terminal_destination')),
    }

def select_aeroapi_candidate(raw_flights, f_date, origin_tz_name, existing_std=None,
                             origin_codes=None, dest_codes=None, selected_candidate_index=None):
    origin_codes = {str(c).upper() for c in (origin_codes or set()) if c}
    dest_codes = {str(c).upper() for c in (dest_codes or set()) if c}

    usable = []
    for index, api_flight in enumerate(raw_flights):
        if flight_matches_departure_local_date(api_flight, f_date, origin_tz_name):
            usable.append((index, api_flight))

    if selected_candidate_index is not None:
        try:
            selected_candidate_index = int(selected_candidate_index)
        except (TypeError, ValueError):
            raise ValueError('Invalid AeroAPI candidate selection')
        for index, api_flight in usable:
            if index == selected_candidate_index:
                return {
                    'ambiguous': False,
                    'match': api_flight,
                    'candidate_index': index,
                    'candidates': [summarize_aeroapi_candidate(i, f) for i, f in usable],
                }
        raise ValueError('Invalid AeroAPI candidate selection')

    route_matches = [
        (index, api_flight)
        for index, api_flight in usable
        if _candidate_matches_route(api_flight, origin_codes, dest_codes)
    ]
    if len(route_matches) == 1:
        index, api_flight = route_matches[0]
        return {
            'ambiguous': False,
            'match': api_flight,
            'candidate_index': index,
            'candidates': [summarize_aeroapi_candidate(i, f) for i, f in usable],
        }

    if len(usable) == 1:
        index, api_flight = usable[0]
        return {
            'ambiguous': False,
            'match': api_flight,
            'candidate_index': index,
            'candidates': [summarize_aeroapi_candidate(i, f) for i, f in usable],
        }

    return {
        'ambiguous': len(usable) > 1,
        'match': None,
        'candidate_index': None,
        'candidates': [summarize_aeroapi_candidate(i, f) for i, f in usable],
    }

def _get_airport_codes(conn, airport_id, uid):
    if not airport_id:
        return set()
    row = conn.execute(
        "SELECT iata_code, icao_code FROM airports WHERE id = ? AND user_id = ?",
        (airport_id, uid)
    ).fetchone()
    if not row:
        return set()
    return {str(code).upper() for code in row if code}

def _get_airport_timezone(conn, airport_id, uid):
    if not airport_id:
        return None
    row = conn.execute(
        "SELECT timezone FROM airports WHERE id = ? AND user_id = ?",
        (airport_id, uid)
    ).fetchone()
    return row[0] if row and row[0] else None


def _aeroapi_ident_candidates(flight_number, airline_id, conn, uid):
    """Return AeroAPI idents in preferred lookup order.

    FlightAware's ``/flights/{ident}`` endpoint is most reliable with an ICAO
    operator ident (for example ``EZY8844``), while people commonly store the
    IATA form (``U28844``). Derive the ICAO form from the flight's linked
    airline and retain the stored value as a safe fallback.
    """
    stored_ident = re.sub(r'\s+', '', str(flight_number or '')).upper()
    candidates = []

    if stored_ident and airline_id:
        row = conn.execute(
            "SELECT iata_code, icao_code FROM airlines WHERE id = ? AND user_id = ?",
            (airline_id, uid),
        ).fetchone()
        if row:
            iata_code = re.sub(r'\s+', '', str(row[0] or '')).upper()
            icao_code = re.sub(r'\s+', '', str(row[1] or '')).upper()
            if iata_code and icao_code and stored_ident.startswith(iata_code):
                suffix = stored_ident[len(iata_code):]
                if suffix:
                    candidates.append(f"{icao_code}{suffix}")

    if stored_ident and stored_ident not in candidates:
        candidates.append(stored_ident)
    return candidates


def _fetch_aeroapi_data_for_flight(flight, conn, uid, start_str, end_str):
    return _fetch_aeroapi_data_for_number(flight[0], flight[9], conn, uid, start_str, end_str)


def _fetch_aeroapi_data_for_number(flight_number, airline_id, conn, uid, start_str, end_str):
    """Look up a flight using its ICAO ident first, then its stored ident."""
    last_error = None
    for ident in _aeroapi_ident_candidates(flight_number, airline_id, conn, uid):
        try:
            flights = fetch_aeroapi_data(ident, start_str, end_str)
        except ValueError as exc:
            last_error = exc
            continue
        if flights:
            return flights

    if last_error is not None:
        raise last_error
    return []

def clean_airport_name(name):
    if not name:
        return name

    cleaned = re.sub(r'\s+', ' ', str(name)).strip()
    suffixes = [
        r'\bInternational\s+Airport\b',
        r'\bIntl\.?\s+Airport\b',
        r'\bRegional\s+Airport\b',
        r'\bMunicipal\s+Airport\b',
        r'\bDomestic\s+Airport\b',
        r'\bAirport\b',
        r'\bAirfield\b',
        r'\bAerodrome\b',
    ]

    for suffix in suffixes:
        updated = re.sub(rf'\s*{suffix}\s*$', '', cleaned, flags=re.IGNORECASE).strip()
        if updated != cleaned:
            cleaned = updated
            break

    cleaned = re.sub(r'\s+', ' ', cleaned).strip(' ,-')
    return cleaned or name

def get_or_create_airport(icao, iata, conn):
    uid = g.user['id']
    icao = str(icao or '').strip().upper() or None
    iata = str(iata or '').strip().upper() or None
    if not iata and not icao: return None
    # Try by ICAO first
    if icao:
        cur = conn.execute("SELECT id FROM airports WHERE icao_code = ? AND user_id = ?", (icao, uid))
        row = cur.fetchone()
        if row: return row[0]
    
    # Try by IATA
    if iata:
        cur = conn.execute("SELECT id FROM airports WHERE iata_code = ? AND user_id = ?", (iata, uid))
        row = cur.fetchone()
        if row: return row[0]
        
    print(f"Creating new airport: {icao}/{iata}")
    # Create New Airport using airportsdata
    ad = airportsdata.load('ICAO')
    info = None
    if icao:
        info = ad.get(icao)
    if not info and iata:
        ad_iata = airportsdata.load('IATA')
        info = ad_iata.get(iata)

    city_id = None
    if info:
        # Check/Create City
        localized = localized_china_airport(info, iata=iata, icao=icao)
        city_name = localized['city'] if localized else info['city']
        country_code = info.get('country')
        cur = conn.execute(
            "SELECT id, timezone, continent FROM cities WHERE name = ? AND (country_code = ? OR (? IN ('CN','HK','MO','TW') AND country_code IN ('CN','HK','MO','TW'))) AND user_id = ?",
            (city_name, country_code, country_code, uid),
        )
        city_row = cur.fetchone()
        
        if city_row:
            city_id = city_row[0]
            db_tz = city_row[1]
            db_cont = city_row[2]
            new_tz = info.get('tz')
            new_cont_calc = continent_from_country_code(country_code)
            
            updates = []
            vals = []
            if not db_tz and new_tz:
                updates.append("timezone = ?")
                vals.append(new_tz)
            if new_cont_calc and db_cont != new_cont_calc:
                updates.append("continent = ?")
                vals.append(new_cont_calc)
            
            if updates:
                vals.extend([city_id, uid])
                conn.execute(f"UPDATE cities SET {', '.join(updates)} WHERE id = ? AND user_id = ?", vals)
        else:
            tz = info.get('tz')
            cont = continent_from_country_code(country_code)
            country_name = localized['country'] if localized else country_code
            try:
                import pycountry
                c_obj = pycountry.countries.get(alpha_2=country_code)
                if c_obj and not localized:
                    country_name = c_obj.name
            except:
                pass

            cur = conn.execute("INSERT INTO cities (user_id, name, country, country_code, timezone, continent) VALUES (?, ?, ?, ?, ?, ?)", 
                             (uid, city_name, country_name, country_code, tz, cont))
            city_id = cur.lastrowid
            
        cur = conn.execute('''
            INSERT INTO airports (user_id, city_id, name, iata_code, icao_code, lat, lon, timezone)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (uid, city_id, localized['airport'] if localized else clean_airport_name(info['name']), info.get('iata'), info.get('icao'), info['lat'], info['lon'], info.get('tz')))
        return cur.lastrowid
    
    return None

def get_or_create_airline(icao, iata, conn):
    uid = g.user['id']
    icao = re.sub(r'\s+', '', str(icao or '')).upper() or None
    iata = re.sub(r'\s+', '', str(iata or '')).upper() or None
    if not iata and icao:
        iata = AIRLINES_ICAO_TO_IATA.get(icao)
    if not icao and not iata:
        return None

    row = None
    if icao:
        row = conn.execute(
            "SELECT id, iata_code, icao_code, name, country FROM airlines WHERE icao_code = ? AND user_id = ?",
            (icao, uid),
        ).fetchone()
    if not row and iata:
        row = conn.execute(
            "SELECT id, iata_code, icao_code, name, country FROM airlines WHERE iata_code = ? AND user_id = ?",
            (iata, uid),
        ).fetchone()
    if row:
        resolved_iata = iata or row[1] or AIRLINES_ICAO_TO_IATA.get(icao)
        localized_name = chinese_airline_name(resolved_iata)
        updates = []
        values = []
        if iata and not row[1]:
            updates.append("iata_code = ?")
            values.append(iata)
        if icao and not row[2]:
            updates.append("icao_code = ?")
            values.append(icao)
        if localized_name and row[3] != localized_name:
            updates.append("name = ?")
            values.append(localized_name)
        if localized_name and row[4] != chinese_country_name('CN'):
            updates.append("country = ?")
            values.append(chinese_country_name('CN'))
        if updates:
            values.extend([row[0], uid])
            conn.execute(
                f"UPDATE airlines SET {', '.join(updates)} WHERE id = ? AND user_id = ?",
                values,
            )
        return row[0]

    name = chinese_airline_name(iata) or iata or icao
    country = chinese_country_name('CN') if chinese_airline_name(iata) else None
    cur = conn.execute(
        "INSERT INTO airlines (user_id, name, iata_code, icao_code, country) VALUES (?, ?, ?, ?, ?)",
        (uid, name, iata, icao, country),
    )
    return cur.lastrowid


def _airline_codes_from_flight_number(flight_number):
    """Resolve the marketing carrier codes embedded in a stored flight number."""
    ident = re.sub(r'\s+', '', str(flight_number or '')).upper()
    iata_match = re.fullmatch(r'([A-Z0-9]{2})([0-9][A-Z0-9]*)', ident)
    if iata_match:
        iata = iata_match.group(1)
        icao = next((code for code, value in AIRLINES_ICAO_TO_IATA.items() if value == iata), None)
        return icao, iata

    icao_match = re.fullmatch(r'([A-Z]{3})([0-9][A-Z0-9]*)', ident)
    if icao_match:
        icao = icao_match.group(1)
        return icao, AIRLINES_ICAO_TO_IATA.get(icao)
    return None, None


def _preferred_airline_codes(flight_number, remote_operator=None):
    """Prefer the marketing carrier recorded by the user over a remote operator."""
    icao, iata = _airline_codes_from_flight_number(flight_number)
    if icao or iata:
        return icao, iata
    operator = re.sub(r'\s+', '', str(remote_operator or '')).upper() or None
    return operator, AIRLINES_ICAO_TO_IATA.get(operator) if operator else None


def _aeroapi_operating_identity(api_flight):
    """Return AeroAPI's operating flight number and whether it is explicit.

    Schedule responses use ``actual_ident*`` for a codeshare's operating flight.
    Flight responses expose the operating carrier/number directly and list the
    marketing numbers in ``codeshares*``.
    """
    for key in ('actual_ident_iata', 'actual_ident', 'actual_ident_icao'):
        number = _normalize_internal_flight_number(api_flight.get(key))
        if number:
            return number, True

    flight_number = re.sub(r'\s+', '', str(api_flight.get('flight_number') or '')).upper()
    if flight_number:
        for key in ('operator_iata', 'operator_icao', 'operator'):
            operator = re.sub(r'\s+', '', str(api_flight.get(key) or '')).upper()
            number = _normalize_internal_flight_number(f'{operator}{flight_number}') if operator else ''
            if number:
                return number, False

    for key in ('ident_iata', 'ident_icao', 'ident'):
        number = _normalize_internal_flight_number(api_flight.get(key))
        if number:
            return number, False
    return None, False


def sync_aeroapi_operating_identity(conn, uid, flight_id, current_flight_number, api_flight):
    """Promote a confirmed operating number and retain the received number as an alias."""
    current = _normalize_internal_flight_number(current_flight_number)
    operating, explicit_actual = _aeroapi_operating_identity(api_flight)
    if not current or not operating or current == operating:
        return None

    raw_codeshares = []
    for key in ('codeshares_iata', 'codeshares'):
        value = api_flight.get(key)
        raw_codeshares.extend(value if isinstance(value, list) else ([value] if value else []))
    codeshares = _normalize_flight_aliases(raw_codeshares, operating, default_source='aeroapi')
    codeshare_numbers = {alias['flight_number'] for alias in codeshares}
    # A /flights result represents the operator, but only rewrite the user's
    # received number when AeroAPI explicitly links it as a codeshare.  The
    # schedules endpoint's actual_ident is already explicit evidence.
    if not explicit_actual and current not in codeshare_numbers:
        return None

    airline_icao, airline_iata = _airline_codes_from_flight_number(operating)
    airline_id = get_or_create_airline(airline_icao, airline_iata, conn)
    conn.execute(
        "UPDATE flights SET flight_number = ?, airline_id = ? WHERE id = ? AND user_id = ?",
        (operating, airline_id, flight_id, uid),
    )
    alias_airline_id = _resolve_alias_airline_id(conn, uid, current)
    conn.execute(
        """INSERT INTO flight_aliases
           (user_id, flight_id, flight_number, alias_type, airline_id, is_booked_number, source)
           VALUES (?, ?, ?, 'codeshare', ?, 1, 'aeroapi')
           ON DUPLICATE KEY UPDATE alias_type = 'codeshare', airline_id = VALUES(airline_id),
               is_booked_number = 1, source = 'aeroapi'""",
        (uid, flight_id, current, alias_airline_id),
    )
    conn.execute(
        "DELETE FROM flight_aliases WHERE flight_id = ? AND user_id = ? AND flight_number = ?",
        (flight_id, uid, operating),
    )
    return {'flight_number': operating, 'booked_flight_number': current, 'airline_id': airline_id}

# --- Calculation API ---
@app.route('/api/calculate_duration', methods=['POST'])
@login_required
def calculate_duration():
    data = request.json
    start_str = data.get('start')
    end_str = data.get('end')
    origin_id = data.get('origin_id')
    dest_id = data.get('dest_id')

    if not start_str or not end_str or not origin_id or not dest_id:
        return jsonify({'error': 'Missing parameters'}), 400

    try:
        conn = database.get_db()
        # Fetch timezones
        cur = conn.execute("SELECT timezone FROM airports WHERE id = ? AND user_id = ?", (origin_id, g.user['id']))
        origin_row = cur.fetchone()
        cur = conn.execute("SELECT timezone FROM airports WHERE id = ? AND user_id = ?", (dest_id, g.user['id']))
        dest_row = cur.fetchone()

        if not origin_row or not dest_row:
             return jsonify({'error': 'Airports not found'}), 404

        times = dict(std=start_str, sta=end_str, origin_timezone=origin_row[0], dest_timezone=dest_row[0])
        options = flight_tracks.duration_options(times, 'std', 'sta')
        return jsonify({'minutes': options[0] if options else None})

    except Exception as e:
        return safe_jsonify_error(e)

# --- Stats API ---
@app.route('/api/stats', methods=['GET'])
@login_required
def get_stats():
    conn = database.get_db()
    uid = g.user['id']

    stats = {
        'totals': {},
        'top': {},
        'breakdowns': {},
        'records': {},
        'distributions': {},
        'quality': {}
    }

    # Visited-cities subquery reused as CTE-style inline (MySQL-compatible, no TEMP TABLE)
    _vc_subq = """
        SELECT a.city_id FROM airports a
        WHERE a.user_id = %s AND a.id IN (
            SELECT f.origin_airport_id FROM flights f WHERE f.user_id = %s
            UNION
            SELECT f.dest_airport_id  FROM flights f WHERE f.user_id = %s
        )
    """

    # Totals
    stats['totals']['flights'] = conn.execute("SELECT COUNT(*) FROM flights WHERE user_id = ?", (uid,)).fetchone()[0]
    stats['totals']['airlines'] = conn.execute("SELECT COUNT(DISTINCT airline_id) FROM flights WHERE user_id = ?", (uid,)).fetchone()[0]
    stats['totals']['aircraft'] = conn.execute("""
        SELECT COUNT(DISTINCT CONCAT(am.model, ' ', am.series))
        FROM flights f
        JOIN aircraft_models am ON f.aircraft_model_id = am.id
        WHERE f.user_id = ?
    """, (uid,)).fetchone()[0]
    stats['totals']['routes'] = conn.execute("SELECT COUNT(DISTINCT CONCAT(origin_airport_id, '-', dest_airport_id)) FROM flights WHERE user_id = ?", (uid,)).fetchone()[0]
    stats['totals']['cities'] = conn.execute(
        f"SELECT COUNT(DISTINCT city_id) FROM ({_vc_subq}) AS vc", (uid, uid, uid)
    ).fetchone()[0]
    stats['totals']['countries'] = conn.execute(
        f"SELECT COUNT(DISTINCT c.country) FROM cities c WHERE c.user_id = ? AND c.id IN ({_vc_subq})", (uid, uid, uid, uid)
    ).fetchone()[0]
    stats['totals']['continents'] = conn.execute(
        f"SELECT COUNT(DISTINCT c.continent) FROM cities c WHERE c.user_id = ? AND c.continent IS NOT NULL AND c.id IN ({_vc_subq})", (uid, uid, uid, uid)
    ).fetchone()[0]
    stats['totals']['airports'] = conn.execute("""
        SELECT COUNT(DISTINCT a.id) FROM airports a
        WHERE a.user_id = ? AND a.id IN (
            SELECT origin_airport_id FROM flights WHERE user_id = ?
            UNION
            SELECT dest_airport_id  FROM flights WHERE user_id = ?
        )
    """, (uid, uid, uid)).fetchone()[0]
    stats['totals']['distance'] = conn.execute(
        "SELECT COALESCE(SUM(distance), 0) FROM flights WHERE user_id = ?", (uid,)
    ).fetchone()[0]
    stats['totals']['duration'] = conn.execute(
        "SELECT COALESCE(SUM(COALESCE(duration_actual, duration_scheduled, 0)), 0) FROM flights WHERE user_id = ?", (uid,)
    ).fetchone()[0]
    stats['totals']['airports_departure'] = conn.execute(
        "SELECT COUNT(DISTINCT origin_airport_id) FROM flights WHERE user_id = ?", (uid,)
    ).fetchone()[0]
    stats['totals']['airports_arrival'] = conn.execute(
        "SELECT COUNT(DISTINCT dest_airport_id) FROM flights WHERE user_id = ?", (uid,)
    ).fetchone()[0]

    def get_top(query, params=()):
        return [{'name': r[0], 'count': r[1], 'extra': r[2] if len(r) > 2 else None}
                for r in conn.execute(query, params).fetchall()]

    stats['top']['continents'] = get_top("""
        SELECT c.continent, COUNT(*) as cnt
        FROM (
            SELECT origin_airport_id as aid FROM flights WHERE user_id = ?
            UNION ALL
            SELECT dest_airport_id as aid FROM flights WHERE user_id = ?
        ) t
        JOIN airports a ON t.aid = a.id AND a.user_id = ?
        JOIN cities c ON a.city_id = c.id AND c.user_id = ?
        WHERE c.continent IS NOT NULL AND c.continent != ''
        GROUP BY c.continent
        ORDER BY cnt DESC
    """, (uid, uid, uid, uid))
    stats['top']['countries'] = get_top("""
        SELECT c.country, COUNT(*) as cnt, c.country_code
        FROM (
            SELECT origin_airport_id as aid FROM flights WHERE user_id = ?
            UNION ALL
            SELECT dest_airport_id as aid FROM flights WHERE user_id = ?
        ) t
        JOIN airports a ON t.aid = a.id AND a.user_id = ?
        JOIN cities c ON a.city_id = c.id AND c.user_id = ?
        GROUP BY c.country, c.country_code
        ORDER BY cnt DESC
    """, (uid, uid, uid, uid))
    stats['top']['cities'] = get_top("""
        SELECT c.name, COUNT(*) as cnt, c.country_code
        FROM (
            SELECT origin_airport_id as aid FROM flights WHERE user_id = ?
            UNION ALL
            SELECT dest_airport_id as aid FROM flights WHERE user_id = ?
        ) t
        JOIN airports a ON t.aid = a.id AND a.user_id = ?
        JOIN cities c ON a.city_id = c.id AND c.user_id = ?
        GROUP BY c.id, c.name, c.country_code
        ORDER BY cnt DESC
    """, (uid, uid, uid, uid))
    stats['top']['airports'] = get_top("""
        SELECT a.iata_code, COUNT(*) as cnt, a.name
        FROM (
            SELECT origin_airport_id as aid FROM flights WHERE user_id = ?
            UNION ALL
            SELECT dest_airport_id as aid FROM flights WHERE user_id = ?
        ) t
        JOIN airports a ON t.aid = a.id AND a.user_id = ?
        GROUP BY a.iata_code, a.name
        ORDER BY cnt DESC
    """, (uid, uid, uid))
    stats['top']['airports_departure'] = get_top("""
        SELECT a.iata_code, COUNT(*) as cnt, a.name
        FROM flights f
        JOIN airports a ON f.origin_airport_id = a.id AND a.user_id = ?
        WHERE f.user_id = ?
        GROUP BY a.iata_code, a.name
        ORDER BY cnt DESC
    """, (uid, uid))
    stats['top']['airports_arrival'] = get_top("""
        SELECT a.iata_code, COUNT(*) as cnt, a.name
        FROM flights f
        JOIN airports a ON f.dest_airport_id = a.id AND a.user_id = ?
        WHERE f.user_id = ?
        GROUP BY a.iata_code, a.name
        ORDER BY cnt DESC
    """, (uid, uid))
    stats['top']['routes'] = get_top("""
        SELECT CONCAT(a1.iata_code, '-', a2.iata_code), COUNT(*) as cnt
        FROM flights f
        JOIN airports a1 ON f.origin_airport_id = a1.id AND a1.user_id = ?
        JOIN airports a2 ON f.dest_airport_id = a2.id AND a2.user_id = ?
        WHERE f.user_id = ?
        GROUP BY f.origin_airport_id, f.dest_airport_id, a1.iata_code, a2.iata_code
        ORDER BY cnt DESC
    """, (uid, uid, uid))
    stats['top']['airlines'] = get_top("""
        SELECT al.name, COUNT(*) as cnt, al.alliance
        FROM flights f
        JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        WHERE f.user_id = ?
        GROUP BY al.id, al.name, al.alliance
        ORDER BY cnt DESC
    """, (uid, uid))
    stats['top']['aircraft'] = get_top("""
        SELECT CONCAT(am.model, ' ', am.series), COUNT(*) as cnt, am.manufacturer
        FROM flights f
        JOIN aircraft_models am ON f.aircraft_model_id = am.id AND am.user_id = ?
        WHERE f.user_id = ?
        GROUP BY am.model, am.series, am.manufacturer
        ORDER BY cnt DESC
    """, (uid, uid))

    stats['flights_by_year'] = [
        {'year': r[0], 'count': r[1]}
        for r in conn.execute(
            "SELECT YEAR(date) as y, COUNT(*) FROM flights WHERE user_id = ? AND date IS NOT NULL AND date != '' GROUP BY y ORDER BY y ASC",
            (uid,)
        ).fetchall()
    ]
    stats['distance_by_year'] = [
        {'year': r[0], 'distance': r[1] or 0}
        for r in conn.execute(
            "SELECT YEAR(date) as y, COALESCE(SUM(distance), 0) FROM flights WHERE user_id = ? AND date IS NOT NULL AND date != '' GROUP BY y ORDER BY y ASC",
            (uid,)
        ).fetchall()
    ]
    stats['duration_by_year'] = [
        {'year': r[0], 'duration': r[1] or 0}
        for r in conn.execute(
            "SELECT YEAR(date) as y, COALESCE(SUM(COALESCE(duration_actual, duration_scheduled, 0)), 0) FROM flights WHERE user_id = ? AND date IS NOT NULL AND date != '' GROUP BY y ORDER BY y ASC",
            (uid,)
        ).fetchall()
    ]
    stats['flights_by_month'] = [
        {'month': r[0], 'count': r[1]}
        for r in conn.execute(
            "SELECT DATE_FORMAT(STR_TO_DATE(date, '%%Y-%%m-%%d'), '%%Y-%%m') AS m, COUNT(*) FROM flights WHERE user_id = ? AND date IS NOT NULL AND date != '' GROUP BY m ORDER BY m ASC",
            (uid,)
        ).fetchall()
        if r[0]
    ]

    yearly_airports = conn.execute("""
        SELECT y, airport_id
        FROM (
            SELECT YEAR(date) AS y, origin_airport_id AS airport_id
            FROM flights
            WHERE user_id = ? AND date IS NOT NULL AND date != '' AND origin_airport_id IS NOT NULL
            UNION
            SELECT YEAR(date) AS y, dest_airport_id AS airport_id
            FROM flights
            WHERE user_id = ? AND date IS NOT NULL AND date != '' AND dest_airport_id IS NOT NULL
        ) t
        WHERE y IS NOT NULL
        ORDER BY y ASC
    """, (uid, uid)).fetchall()
    seen_airports = set()
    cumulative_by_year = {}
    for year, airport_id in yearly_airports:
        seen_airports.add(airport_id)
        cumulative_by_year[year] = len(seen_airports)
    stats['cumulative_airports_by_year'] = [
        {'year': year, 'count': count}
        for year, count in cumulative_by_year.items()
    ]

    # Calculate new airports unlocked in each year
    airport_first_year = {}
    for year, airport_id in yearly_airports:
        if airport_id not in airport_first_year:
            airport_first_year[airport_id] = year
    
    new_airports_by_year = {}
    for airport_id, year in airport_first_year.items():
        new_airports_by_year[year] = new_airports_by_year.get(year, 0) + 1
        
    stats['new_airports_by_year'] = [
        {'year': year, 'count': count}
        for year, count in sorted(new_airports_by_year.items())
    ]

    # Calculate cumulative cities visited by year
    yearly_cities = conn.execute("""
        SELECT y, city_id
        FROM (
            SELECT YEAR(date) AS y, a.city_id
            FROM flights f
            JOIN airports a ON f.origin_airport_id = a.id AND a.user_id = ?
            WHERE f.user_id = ? AND date IS NOT NULL AND date != '' AND a.city_id IS NOT NULL
            UNION
            SELECT YEAR(date) AS y, a.city_id
            FROM flights f
            JOIN airports a ON f.dest_airport_id = a.id AND a.user_id = ?
            WHERE f.user_id = ? AND date IS NOT NULL AND date != '' AND a.city_id IS NOT NULL
        ) t
        WHERE y IS NOT NULL
        ORDER BY y ASC
    """, (uid, uid, uid, uid)).fetchall()
    
    seen_cities = set()
    cumulative_cities = {}
    for year, city_id in yearly_cities:
        seen_cities.add(city_id)
        cumulative_cities[year] = len(seen_cities)
        
    stats['cumulative_cities_by_year'] = [
        {'year': year, 'count': count}
        for year, count in cumulative_cities.items()
    ]

    # Calculate cumulative countries visited by year
    yearly_countries = conn.execute("""
        SELECT y, country
        FROM (
            SELECT YEAR(date) AS y, c.country
            FROM flights f
            JOIN airports a ON f.origin_airport_id = a.id AND a.user_id = ?
            JOIN cities c ON a.city_id = c.id AND c.user_id = ?
            WHERE f.user_id = ? AND date IS NOT NULL AND date != '' AND c.country IS NOT NULL AND c.country != ''
            UNION
            SELECT YEAR(date) AS y, c.country
            FROM flights f
            JOIN airports a ON f.dest_airport_id = a.id AND a.user_id = ?
            JOIN cities c ON a.city_id = c.id AND c.user_id = ?
            WHERE f.user_id = ? AND date IS NOT NULL AND date != '' AND c.country IS NOT NULL AND c.country != ''
        ) t
        WHERE y IS NOT NULL
        ORDER BY y ASC
    """, (uid, uid, uid, uid, uid, uid)).fetchall()
    
    seen_countries = set()
    cumulative_countries = {}
    for year, country in yearly_countries:
        seen_countries.add(country)
        cumulative_countries[year] = len(seen_countries)
        
    stats['cumulative_countries_by_year'] = [
        {'year': year, 'count': count}
        for year, count in cumulative_countries.items()
    ]

    # Calculate cumulative mileage by year and month
    yearly_monthly_dist = conn.execute("""
        SELECT YEAR(date) AS y, MONTH(date) AS m, COALESCE(SUM(distance), 0) AS dist
        FROM flights
        WHERE user_id = ? AND date IS NOT NULL AND date != ''
        GROUP BY y, m
        ORDER BY y ASC, m ASC
    """, (uid,)).fetchall()

    cumulative_yearly_monthly = {}
    for year in set(r[0] for r in yearly_monthly_dist):
        cumulative_yearly_monthly[year] = [0] * 12
        
    for year, month, dist in yearly_monthly_dist:
        if 1 <= month <= 12:
            cumulative_yearly_monthly[year][month - 1] = dist
            
    for year, monthly_dists in cumulative_yearly_monthly.items():
        cum_sum = 0
        for i in range(12):
            cum_sum += monthly_dists[i]
            monthly_dists[i] = cum_sum
            
    stats['cumulative_mileage_by_year_month'] = [
        {'year': year, 'data': data}
        for year, data in sorted(cumulative_yearly_monthly.items())
    ]

    stats['breakdowns']['alliance'] = {r[0]: r[1] for r in conn.execute("""
        SELECT al.alliance, COUNT(*)
        FROM flights f JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        WHERE f.user_id = ? AND al.alliance IS NOT NULL AND al.alliance != ''
        GROUP BY al.alliance
    """, (uid, uid)).fetchall()}
    stats['breakdowns']['manufacturer'] = {r[0]: r[1] for r in conn.execute("""
        SELECT am.manufacturer, COUNT(*)
        FROM flights f JOIN aircraft_models am ON f.aircraft_model_id = am.id AND am.user_id = ?
        WHERE f.user_id = ?
        GROUP BY am.manufacturer
    """, (uid, uid)).fetchall()}

    stats['breakdowns']['airline_categories'] = {r[0]: r[1] for r in conn.execute("""
        SELECT
            CASE
                WHEN COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%SkyTeam%%'
                  OR COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%天合%%' THEN 'SkyTeam'
                WHEN COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%Star Alliance%%'
                  OR COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%星空%%' THEN 'Star Alliance'
                WHEN COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%Oneworld%%'
                  OR COALESCE(al.alliance, al.frequent_flyer_program, '') LIKE '%%寰宇%%' THEN 'Oneworld'
                WHEN LOWER(al.name) REGEXP 'ryanair|easyjet|airasia|southwest|jetstar|scoot|spring|vietjet|cebu|wizz|frontier|spirit|norse|peach|zipair|hk express|flynas|flydubai|low cost|low-cost|lowcost|廉航' THEN 'Low-cost'
                ELSE 'Other'
            END AS airline_category,
            COUNT(*)
        FROM flights f
        JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        WHERE f.user_id = ?
        GROUP BY airline_category
    """, (uid, uid)).fetchall()}
    for category in ['SkyTeam', 'Star Alliance', 'Oneworld', 'Low-cost', 'Other']:
        stats['breakdowns']['airline_categories'].setdefault(category, 0)

    stats['records']['longest_distance'] = query_db("""
        SELECT f.flight_number, f.date, f.distance, a1.iata_code AS origin, a2.iata_code AS dest
        FROM flights f
        LEFT JOIN airports a1 ON f.origin_airport_id = a1.id AND a1.user_id = ?
        LEFT JOIN airports a2 ON f.dest_airport_id = a2.id AND a2.user_id = ?
        WHERE f.user_id = ? AND f.distance IS NOT NULL
        ORDER BY f.distance DESC
        LIMIT 1
    """, (uid, uid, uid), one=True) or {}
    stats['records']['longest_duration'] = query_db("""
        SELECT f.flight_number, f.date, COALESCE(f.duration_actual, f.duration_scheduled, 0) AS duration,
               a1.iata_code AS origin, a2.iata_code AS dest
        FROM flights f
        LEFT JOIN airports a1 ON f.origin_airport_id = a1.id AND a1.user_id = ?
        LEFT JOIN airports a2 ON f.dest_airport_id = a2.id AND a2.user_id = ?
        WHERE f.user_id = ? AND COALESCE(f.duration_actual, f.duration_scheduled) IS NOT NULL
        ORDER BY duration DESC
        LIMIT 1
    """, (uid, uid, uid), one=True) or {}
    stats['records']['most_frequent_route'] = query_db("""
        SELECT CONCAT(a1.iata_code, '-', a2.iata_code) AS route, COUNT(*) AS count
        FROM flights f
        JOIN airports a1 ON f.origin_airport_id = a1.id AND a1.user_id = ?
        JOIN airports a2 ON f.dest_airport_id = a2.id AND a2.user_id = ?
        WHERE f.user_id = ?
        GROUP BY f.origin_airport_id, f.dest_airport_id, a1.iata_code, a2.iata_code
        ORDER BY count DESC
        LIMIT 1
    """, (uid, uid, uid), one=True) or {}

    stats['distributions']['route_distance_buckets'] = [
        {'name': r[0], 'count': r[1]}
        for r in conn.execute("""
            SELECT
                CASE
                    WHEN distance IS NULL THEN 'Unknown'
                    WHEN distance < 500 THEN '<500 km'
                    WHEN distance < 1500 THEN '500-1,499 km'
                    WHEN distance < 4000 THEN '1,500-3,999 km'
                    WHEN distance < 7000 THEN '4,000-6,999 km'
                    ELSE '7,000+ km'
                END AS bucket,
                COUNT(*)
            FROM flights
            WHERE user_id = ?
            GROUP BY bucket
            ORDER BY MIN(COALESCE(distance, 999999)) ASC
        """, (uid,)).fetchall()
    ]
    stats['distributions']['flight_class'] = [
        {'name': r[0] or 'Unknown', 'count': r[1]}
        for r in conn.execute("""
            SELECT COALESCE(NULLIF(flight_class, ''), 'Unknown'), COUNT(*)
            FROM flights
            WHERE user_id = ?
            GROUP BY COALESCE(NULLIF(flight_class, ''), 'Unknown')
            ORDER BY COUNT(*) DESC
        """, (uid,)).fetchall()
    ]
    stats['distributions']['domestic_international'] = [
        {'name': r[0], 'count': r[1]}
        for r in conn.execute("""
            SELECT
                CASE
                    WHEN oc.country_code IS NULL OR dc.country_code IS NULL THEN 'Unknown'
                    WHEN oc.country_code = dc.country_code THEN 'Domestic'
                    ELSE 'International'
                END AS route_type,
                COUNT(*)
            FROM flights f
            LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
            LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
            LEFT JOIN cities oc ON oa.city_id = oc.id AND oc.user_id = ?
            LEFT JOIN cities dc ON da.city_id = dc.id AND dc.user_id = ?
            WHERE f.user_id = ?
            GROUP BY route_type
            ORDER BY COUNT(*) DESC
        """, (uid, uid, uid, uid, uid)).fetchall()
    ]

    # Calculate day/night flights breakdown
    day_count = 0
    night_count = 0
    unknown_count = 0
    time_rows = conn.execute("SELECT atd, std FROM flights WHERE user_id = ?", (uid,)).fetchall()
    for atd_s, std_s in time_rows:
        time_str = atd_s or std_s
        if not time_str:
            unknown_count += 1
            continue
        try:
            parts = time_str.replace('T', ' ').split(' ')
            if len(parts) >= 2:
                time_part = parts[1]
                hour = int(time_part.split(':')[0])
                if 6 <= hour < 18:
                    day_count += 1
                else:
                    night_count += 1
            else:
                unknown_count += 1
        except Exception:
            unknown_count += 1

    stats['distributions']['day_night'] = [
        {'name': 'Day', 'count': day_count},
        {'name': 'Night', 'count': night_count},
        {'name': 'Unknown', 'count': unknown_count}
    ]

    # Calculate OTP (On-time performance) and Delays
    dep_delays = []
    arr_delays = []
    on_time_count = 0
    total_with_arr_time = 0
    
    time_delay_rows = conn.execute("SELECT std, atd, sta, ata FROM flights WHERE user_id = ?", (uid,)).fetchall()
    
    def parse_flight_dt(dt_str):
        if not dt_str: return None
        dt_str = dt_str.replace('T', ' ')
        for fmt in ["%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"]:
            try:
                return datetime.strptime(dt_str, fmt)
            except ValueError:
                pass
        return None

    for std_s, atd_s, sta_s, ata_s in time_delay_rows:
        std_dt = parse_flight_dt(std_s)
        atd_dt = parse_flight_dt(atd_s)
        sta_dt = parse_flight_dt(sta_s)
        ata_dt = parse_flight_dt(ata_s)
        
        if std_dt and atd_dt:
            diff = (atd_dt - std_dt).total_seconds() / 60.0
            dep_delays.append(max(0.0, diff))
            
        if sta_dt and ata_dt:
            diff = (ata_dt - sta_dt).total_seconds() / 60.0
            arr_delays.append(max(0.0, diff))
            total_with_arr_time += 1
            # Same rule as flightPunctuality() in journey-stats.js.
            if diff < 15:
                on_time_count += 1
    
    avg_dep_delay = round(sum(dep_delays) / len(dep_delays), 1) if dep_delays else 0.0
    avg_arr_delay = round(sum(arr_delays) / len(arr_delays), 1) if arr_delays else 0.0
    on_time_rate = round((on_time_count / total_with_arr_time) * 100, 1) if total_with_arr_time else None
    
    stats['quality']['on_time_performance'] = {
        'avg_departure_delay': avg_dep_delay,
        'avg_arrival_delay': avg_arr_delay,
        'on_time_rate': on_time_rate,
        'total_tracked': total_with_arr_time
    }

    stats['quality']['missing_aircraft'] = conn.execute(
        "SELECT COUNT(*) FROM flights WHERE user_id = ? AND aircraft_model_id IS NULL", (uid,)
    ).fetchone()[0]
    stats['quality']['missing_registration'] = conn.execute(
        "SELECT COUNT(*) FROM flights WHERE user_id = ? AND (registration IS NULL OR registration = '')", (uid,)
    ).fetchone()[0]
    stats['quality']['missing_actual_times'] = conn.execute(
        "SELECT COUNT(*) FROM flights WHERE user_id = ? AND ((atd IS NULL OR atd = '') OR (ata IS NULL OR ata = ''))", (uid,)
    ).fetchone()[0]
    stats['quality']['missing_distance'] = conn.execute(
        "SELECT COUNT(*) FROM flights WHERE user_id = ? AND distance IS NULL", (uid,)
    ).fetchone()[0]
    stats['quality']['missing_airport_coordinates'] = conn.execute(
        "SELECT COUNT(*) FROM airports WHERE user_id = ? AND (lat IS NULL OR lon IS NULL)", (uid,)
    ).fetchone()[0]
    stats['quality']['missing_airline_logos'] = conn.execute(
        "SELECT COUNT(*) FROM airlines WHERE user_id = ? AND (logo_url IS NULL OR logo_url = '') AND (logo_source_url IS NULL OR logo_source_url = '')", (uid,)
    ).fetchone()[0]

    return jsonify(stats)

# --- Entity Detail APIs ---
def _entity_response(entity_type, entity, stats=None, related=None):
    if not entity:
        return jsonify({'error': 'Not found'}), 404
    return jsonify({'type': entity_type, 'entity': entity, 'stats': stats or {}, 'related': related or {}})


def _related_flights(where_clause, params):
    flights = query_db(f'''
        SELECT f.id, f.date, f.flight_number, f.airline_id, f.aircraft_model_id,
               f.origin_airport_id, f.dest_airport_id, f.distance, f.duration_actual,
               f.std, f.atd, oa.timezone AS origin_timezone,
               oa.iata_code AS origin_code, da.iata_code AS dest_code, al.name AS airline_name
        FROM flights f
        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
        LEFT JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        WHERE f.user_id = ? AND ({where_clause})
        ORDER BY f.date DESC
    ''', params)
    for flight in flights or []:
        flight.update(flight_tracks.timing(flight))
    return flight_tracks.newest_first(flights or [])[:50]


@app.route('/api/entities/flights/<int:id>', methods=['GET'])
@login_required
def get_flight_entity(id):
    uid = g.user['id']
    entity = query_db('''
        SELECT f.*, oa.name AS origin_name, oa.iata_code AS origin_code,
               oa.icao_code AS origin_icao, oa.lat AS origin_lat, oa.lon AS origin_lon, oa.timezone AS origin_timezone,
               da.name AS dest_name, da.iata_code AS dest_code,
               da.icao_code AS dest_icao, da.lat AS dest_lat, da.lon AS dest_lon, da.timezone AS dest_timezone,
               al.name AS airline_name, al.logo_url AS airline_logo_url,
               al.logo_source_url AS airline_logo_source_url,
               CONCAT(am.manufacturer, ' ', COALESCE(am.name, am.model)) AS aircraft_model
        FROM flights f
        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
        LEFT JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        LEFT JOIN aircraft_models am ON f.aircraft_model_id = am.id AND am.user_id = ?
        WHERE f.id = ? AND f.user_id = ?
    ''', (uid, uid, uid, uid, id, uid), one=True)
    if entity:
        entity.pop('track_data', None)
        entity.update(flight_tracks.planned_figures(entity))
        jobs = query_db("""
            SELECT job_type, status, run_at_utc FROM flight_aeroapi_jobs
            WHERE user_id = ? AND flight_id = ? AND status <> 'done'
            ORDER BY run_at_utc
        """, (uid, id))
        for job in jobs:
            job['run_at_utc'] = _as_utc(job['run_at_utc']).isoformat()
        entity['aeroapi_jobs'] = jobs
        entity['flight_aliases'] = _flight_aliases_for_user(database.get_db(), uid, id)
        entity['codeshare_flight_numbers'] = ', '.join(
            alias['flight_number'] for alias in entity['flight_aliases']
            if alias['alias_type'] == 'codeshare'
        )
    return _entity_response('flights', entity)


def generate_geodesic_points(lat1, lon1, lat2, lon2, num_points=40):
    """Great-circle estimate with no invented telemetry."""
    lat1_r, lon1_r = math.radians(lat1), math.radians(lon1)
    lat2_r, lon2_r = math.radians(lat2), math.radians(lon2)

    d = 2 * math.asin(math.sqrt(
        math.sin((lat2_r - lat1_r) / 2) ** 2 +
        math.cos(lat1_r) * math.cos(lat2_r) * math.sin((lon2_r - lon1_r) / 2) ** 2
    ))

    if d < 1e-6:
        return []

    points = []
    for i in range(num_points):
        f = i / (num_points - 1)
        a = math.sin((1 - f) * d) / math.sin(d)
        b = math.sin(f * d) / math.sin(d)
        x = a * math.cos(lat1_r) * math.cos(lon1_r) + b * math.cos(lat2_r) * math.cos(lon2_r)
        y = a * math.cos(lat1_r) * math.sin(lon1_r) + b * math.cos(lat2_r) * math.sin(lon2_r)
        z = a * math.sin(lat1_r) + b * math.sin(lat2_r)

        lat_i = math.degrees(math.atan2(z, math.sqrt(x ** 2 + y ** 2)))
        lon_i = math.degrees(math.atan2(y, x))

        points.append({'lat': round(lat_i, 5), 'lon': round(lon_i, 5)})
    return points


def _track_match(flight, candidates):
    origin = {flight[k] for k in ('origin_code', 'origin_icao') if flight[k]}
    dest = {flight[k] for k in ('dest_code', 'dest_icao') if flight[k]}
    # A single date match is insufficient for a multi-leg flight.
    matches = [f for f in candidates if _candidate_matches_route(f, origin, dest)
               and flight_matches_departure_local_date(f, str(flight['date']), flight['origin_timezone'])]
    if len(matches) != 1:
        return None
    match = matches[0]
    if match.get('actual_on') or match.get('actual_in'):
        return match.get('fa_flight_id')
    return None


def _fetch_track_positions(fa_id):
    key = _get_user_api_key()
    response = requests.get(f'https://aeroapi.flightaware.com/aeroapi/flights/{fa_id}/track',
                            headers={'x-apikey': key}, timeout=8)
    response.raise_for_status()
    return [
        dict(lat=p.get('latitude'), lon=p.get('longitude'), alt=p.get('altitude'),
             spd=p.get('groundspeed'), timestamp=p.get('timestamp'), update_type=p.get('update_type'))
        for p in response.json().get('positions', []) if isinstance(p, dict)
    ]


def _track_flight(id, uid):
    return query_db('''
        SELECT f.id, f.flight_number, f.airline_id, f.date, f.track_data, f.std, f.sta, f.atd, f.ata,
               f.origin_airport_id, f.dest_airport_id,
               oa.lat AS origin_lat, oa.lon AS origin_lon, oa.iata_code AS origin_code,
               oa.icao_code AS origin_icao, oa.timezone AS origin_timezone,
               da.lat AS dest_lat, da.lon AS dest_lon, da.iata_code AS dest_code,
               da.icao_code AS dest_icao, da.timezone AS dest_timezone
        FROM flights f
        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
        WHERE f.id = ? AND f.user_id = ?
    ''', (uid, uid, id, uid), one=True)


def _archive_track(flight, uid, fa_id, previous=None):
    if not fa_id:
        return None
    raw = _fetch_track_positions(fa_id)
    track = flight_tracks.recording(raw, flight)
    if not track or (previous and not flight_tracks.can_replace(previous, track)):
        return None
    stamp = datetime.now(pytz.utc).isoformat()
    payload = json.dumps(dict(version=1, identity=flight_tracks.identity(flight),
                              fa_flight_id=fa_id, fetched_at=stamp, points=raw), allow_nan=False)
    # A slow response must not replace a newer cache or a different flight.
    conn = database.get_db()
    try:
        cur = conn.execute("""UPDATE flights SET track_data = ? WHERE id = ? AND user_id = ?
                              AND flight_number = ? AND date = ? AND origin_airport_id = ?
                              AND dest_airport_id = ? AND track_data <=> ?""",
                           (payload, flight['id'], uid, flight['flight_number'], flight['date'],
                            flight['origin_airport_id'], flight['dest_airport_id'], flight['track_data']))
        conn.commit()
        if cur.rowcount == 1:
            return dict(track, fetched_at=stamp)
    except Exception:
        conn.rollback()
        raise
    return None


def _archive_arrival_track(uid, flight_id, candidate):
    # Reuse the candidate already resolved by the arrival job. A failed
    # optional download must never fail or reschedule the flight update.
    try:
        flight = _track_flight(flight_id, uid)
        if not flight or not flight['ata'] or flight_tracks.cached(flight):
            return
        fa_id = _track_match(flight, [candidate])
        _archive_track(flight, uid, fa_id)
    except Exception as exc:
        current_app.logger.warning('Arrival track unavailable for flight %s (%s)', flight_id, type(exc).__name__)


def _track_refresh_reason(exc):
    # Only emit stable codes. Provider responses may contain private details.
    if isinstance(exc, (requests.Timeout, TimeoutError)) or isinstance(exc.__context__, requests.Timeout):
        return 'timeout'
    if isinstance(exc, requests.ConnectionError) or str(exc).startswith('Connection Error:'):
        return 'connection'
    if str(exc).startswith('Date exceeding API plan limit'):
        return 'history_required'
    status = getattr(getattr(exc, 'response', None), 'status_code', None)
    if str(exc).startswith('API Status '):
        status = str(exc).split()[-1]
    return {'401': 'access', '403': 'access', '429': 'rate_limit'}.get(str(status), 'lookup_failed')


@app.route('/api/flights/<int:id>/track', methods=['GET', 'POST'])
@login_required
def get_flight_track(id):
    uid = g.user['id']
    flight = _track_flight(id, uid)
    if not flight:
        return jsonify(error='Flight not found'), 404

    now = datetime.now(pytz.utc)
    done = flight_tracks.completed(flight, now)
    previous = flight_tracks.cached(flight) if done else None
    refresh = request.method == 'POST'
    can_fetch = bool(done and flight['flight_number'] and flight['date']
                     and (flight['origin_code'] or flight['origin_icao'])
                     and (flight['dest_code'] or flight['dest_icao'])
                     and g.user.get('api_key_encrypted'))
    cutoff = now - timedelta(days=10) + timedelta(seconds=10)
    departure = (flight_tracks.local_time(flight, 'std', 'origin')
                 or flight_tracks.local_time(flight, 'atd', 'origin'))
    if not departure:
        day_start = flight_tracks.local_time(flight, 'date', 'origin')
        if day_start:
            departure = day_start + timedelta(hours=24 if flight['origin_timezone'] else 36)
    expired = bool(done and departure and departure <= cutoff)
    can_fetch = can_fetch and not expired
    info = dict(id=id, can_refresh=can_fetch, cached=bool(previous),
                refresh_reason='history_required' if expired else None)
    if previous and not refresh:
        return jsonify(**info, **previous)

    # Viewing a flight never spends AeroAPI quota. Explicit refresh uses
    # the same date and airport checks as the scheduled arrival download.
    lookup_failed = False
    if can_fetch and refresh:
        try:
            origin_tz = flight['origin_timezone']
            day = str(flight['date'])
            window = (build_aeroapi_departure_day_window(day, origin_tz) if origin_tz
                      else build_aeroapi_unknown_timezone_window(day))
            # The departure day can straddle the rolling API limit.
            start = max(window[0], cutoff.strftime('%Y-%m-%dT%H:%M:%SZ'))
            fa_id = _track_match(flight, _fetch_aeroapi_data_for_number(
                flight['flight_number'], flight.get('airline_id'), database.get_db(), uid, start, window[1]))
            if not fa_id:
                info['refresh_reason'] = 'no_match'
            track = _archive_track(flight, uid, fa_id, previous)
            if track:
                return jsonify(id=id, can_refresh=True, cached=False, refreshed=True, **track)
        except Exception as exc:
            lookup_failed = True
            reason = _track_refresh_reason(exc)
            info['refresh_reason'] = reason
            if reason == 'history_required':
                info['can_refresh'] = False
            current_app.logger.warning('Track refresh failed for flight %s (%s, %s)', id, reason, type(exc).__name__)
    info['lookup_failed'] = lookup_failed
    if previous:
        return jsonify(**info, **previous, refreshed=False)

    origin, dest = (flight_tracks.airport(flight, side) for side in ('origin', 'dest'))
    points = generate_geodesic_points(*origin, *dest, num_points=35) if origin and dest else []
    status = ('estimated' if done else 'upcoming') if len(points) > 1 else 'unavailable'
    return jsonify(**info, status=status, source='great_circle' if points else 'none',
                   points=points, gaps=[], refreshed=False)


@app.route('/api/entities/airlines/<int:id>', methods=['GET'])
@login_required
def get_airline_entity(id):
    uid = g.user['id']
    entity = query_db("SELECT * FROM airlines WHERE id = ? AND user_id = ?", (id, uid), one=True)
    stats = query_db('''SELECT COUNT(*) AS flights, COALESCE(SUM(distance), 0) AS distance,
                        COALESCE(SUM(COALESCE(duration_actual, duration_scheduled)), 0) AS duration
                        FROM flights WHERE airline_id = ? AND user_id = ?''', (id, uid), one=True)
    related = {'flights': _related_flights('f.airline_id = ?', (uid, uid, uid, uid, id))} if entity else {}
    return _entity_response('airlines', entity, stats, related)


@app.route('/api/entities/airports/<int:id>', methods=['GET'])
@login_required
def get_airport_entity(id):
    uid = g.user['id']
    entity = query_db('''SELECT a.*, c.name AS city_name, c.country, c.country_code
                         FROM airports a LEFT JOIN cities c ON a.city_id = c.id AND c.user_id = ?
                         WHERE a.id = ? AND a.user_id = ?''', (uid, id, uid), one=True)
    stats = query_db('''SELECT COUNT(*) AS visits, SUM(origin_airport_id = ?) AS departures,
                        SUM(dest_airport_id = ?) AS arrivals FROM flights
                        WHERE user_id = ? AND (origin_airport_id = ? OR dest_airport_id = ?)''',
                     (id, id, uid, id, id), one=True)
    related = {'flights': _related_flights('f.origin_airport_id = ? OR f.dest_airport_id = ?', (uid, uid, uid, uid, id, id))} if entity else {}
    return _entity_response('airports', entity, stats, related)


@app.route('/api/entities/cities/<int:id>', methods=['GET'])
@login_required
def get_city_entity(id):
    uid = g.user['id']
    entity = query_db("SELECT * FROM cities WHERE id = ? AND user_id = ?", (id, uid), one=True)
    airports = query_db("SELECT * FROM airports WHERE city_id = ? AND user_id = ? ORDER BY name", (id, uid)) if entity else []
    stats = query_db('''SELECT COUNT(*) AS visits FROM flights f
                        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
                        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
                        WHERE f.user_id = ? AND (oa.city_id = ? OR da.city_id = ?)''', (uid, uid, uid, id, id), one=True)
    flights = _related_flights('EXISTS (SELECT 1 FROM airports ca WHERE ca.user_id = ? AND ca.city_id = ? AND ca.id IN (f.origin_airport_id, f.dest_airport_id))', (uid, uid, uid, uid, uid, id)) if entity else []
    return _entity_response('cities', entity, stats, {'airports': airports, 'flights': flights})


@app.route('/api/entities/aircraft_models/<int:id>', methods=['GET'])
@login_required
def get_aircraft_model_entity(id):
    uid = g.user['id']
    entity = query_db("SELECT * FROM aircraft_models WHERE id = ? AND user_id = ?", (id, uid), one=True)
    stats = query_db('''SELECT COUNT(*) AS flights, COALESCE(SUM(distance), 0) AS distance,
                        COALESCE(SUM(COALESCE(duration_actual, duration_scheduled)), 0) AS duration,
                        COUNT(DISTINCT registration) AS registrations
                        FROM flights WHERE aircraft_model_id = ? AND user_id = ?''', (id, uid), one=True)
    related = {'flights': _related_flights('f.aircraft_model_id = ?', (uid, uid, uid, uid, id))} if entity else {}
    return _entity_response('aircraft_models', entity, stats, related)

# --- End Entity Detail APIs ---

def _journey_departure_utc(flight):
    """Return a reliable instant only when the local departure is unambiguous."""
    value = next((flight.get(key) for key in ('atd', 'dep_time_actual', 'std', 'dep_time_scheduled')
                  if flight.get(key)), None)
    if not value:
        return None
    text = str(value).strip()
    if re.fullmatch(r'\d{4}', text):
        text = text[:2] + ':' + text[2:]
    if re.fullmatch(r'\d{2}:\d{2}(:\d{2})?', text):
        text = f"{flight.get('date')} {text}"
    if not re.match(r'\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}', text):
        return None
    try:
        departure = datetime.fromisoformat(text.replace('Z', '+00:00'))
        if departure.tzinfo is None:
            if not flight.get('origin_timezone'):
                return None
            zone = pytz.timezone(flight['origin_timezone'])
            departure = zone.localize(departure, is_dst=None)
        return departure.astimezone(pytz.utc).isoformat()
    except (ValueError, OverflowError, pytz.UnknownTimeZoneError, pytz.InvalidTimeError):
        return None


def _quality_jobs(uid):
    # Age comes from the database clock, which also wrote updated_at.
    return query_db("""
        SELECT flight_id, job_type, status, TIMESTAMPDIFF(MINUTE, updated_at, NOW()) AS idle_minutes
        FROM flight_aeroapi_jobs WHERE user_id = ? AND status IN ('failed', 'manual_required', 'running')
    """, (uid,)) or []


@app.route('/api/data-quality', methods=['GET'])
@login_required
def get_data_quality():
    uid = g.user['id']
    airports, airlines, cities, models = (
        query_db(f'SELECT * FROM {table} WHERE user_id = ? ORDER BY name', (uid,)) or []
        for table in ('airports', 'airlines', 'cities', 'aircraft_models'))
    return jsonify(data_quality.report(_detailed_flights(database.get_db(), uid), _quality_jobs(uid),
                                       airports, airlines, cities, models, datetime.now(pytz.utc)))


@app.route('/api/flights/detailed', methods=['GET'])
@login_required
def get_detailed_flights():
    uid = g.user['id']
    flights = _detailed_flights(database.get_db(), uid)
    found = data_quality.check_flights(flights, _quality_jobs(uid), datetime.now(pytz.utc))
    for flight in flights:
        flight['issues'] = [item for item in found.get(flight['id'], []) if item['level'] != 'optional']
    return jsonify(flights)


def _detailed_flights(conn, uid):
    cursor = conn.execute('''
        SELECT f.*,
               oa.iata_code as origin_code, oa.name as origin_name, oa.lat as origin_lat, oa.lon as origin_lon, oa.city_id as origin_city_id, oa.timezone as origin_timezone, oc.name as origin_city_name,
               da.iata_code as dest_code, da.name as dest_name, da.lat as dest_lat, da.lon as dest_lon, da.city_id as dest_city_id, da.timezone as dest_timezone, dc.name as dest_city_name,
               al.name as airline_name, al.iata_code as airline_iata_code, al.icao_code as airline_icao_code,
               al.alliance as airline_alliance, al.country as airline_country, al.frequent_flyer_program as airline_ff_program,
               al.logo_url as airline_logo_url, al.logo_source_url as airline_logo_source_url,
               CONCAT(am.manufacturer, ' ', COALESCE(am.name, am.model)) as aircraft_model,
               am.manufacturer, am.model as aircraft_base_model, am.series as aircraft_series,
               am.tags_generation as model_tag_generation,
               am.tags_winglets as model_tag_winglets,
               am.tags_config as model_tag_config
        FROM flights f
        LEFT JOIN airports oa ON f.origin_airport_id = oa.id AND oa.user_id = ?
        LEFT JOIN airports da ON f.dest_airport_id = da.id AND da.user_id = ?
        LEFT JOIN cities oc ON oa.city_id = oc.id AND oc.user_id = ?
        LEFT JOIN cities dc ON da.city_id = dc.id AND dc.user_id = ?
        LEFT JOIN airlines al ON f.airline_id = al.id AND al.user_id = ?
        LEFT JOIN aircraft_models am ON f.aircraft_model_id = am.id AND am.user_id = ?
        WHERE f.user_id = ?
        ORDER BY f.date DESC
    ''', (uid, uid, uid, uid, uid, uid, uid))

    aliases_by_flight = {}
    for alias in _flight_aliases_for_user(conn, uid):
        aliases_by_flight.setdefault(alias['flight_id'], []).append(alias)

    flights = []
    col_names = [d[0] for d in cursor.description]

    for row in cursor.fetchall():
        item = dict(zip(col_names, row))
        item.pop('track_data', None)
        item['departure_utc'] = _journey_departure_utc(item)
        item.update(flight_tracks.planned_figures(item))
        item.update(flight_tracks.timing(item))
        item['flight_aliases'] = aliases_by_flight.get(item['id'], [])
        item['codeshare_flight_numbers'] = ', '.join(
            alias['flight_number'] for alias in item['flight_aliases']
            if alias['alias_type'] == 'codeshare'
        )
        item['origin'] = {
            'lat': item['origin_lat'],
            'lon': item['origin_lon'],
            'code': item['origin_code'],
            'name': item['origin_name']
        }
        item['dest'] = {
            'lat': item['dest_lat'],
            'lon': item['dest_lon'],
            'code': item['dest_code'],
            'name': item['dest_name']
        }
        flights.append(item)

    return flight_tracks.newest_first(flights)

def _run_ident_update(flight, f_num_clean, f_date, origin_tz_name, conn, uid, flight_id, force, refresh=False):
    """Precise update via /flights/{ident}. Only usable within AeroAPI's 2-day future window."""
    try:
        if origin_tz_name:
            start_window, end_window = build_aeroapi_departure_day_window(f_date, origin_tz_name)
        else:
            start_window, end_window = build_aeroapi_unknown_timezone_window(f_date)
    except ValueError as e:
        return {'error': str(e)}

    try:
        raw_flights = _fetch_aeroapi_data_for_flight(
            flight, conn, uid, start_window, end_window
        )
    except ValueError as e:
        return {'error': str(e)}
    except Exception:
        return {'error': 'API unexpected error'}

    if not raw_flights:
        if force: return {'error': 'No data found in AeroAPI'}
        return {'message': 'No data found'}

    selection = select_aeroapi_candidate(
        raw_flights,
        f_date,
        origin_tz_name,
        existing_std=flight[4],
        origin_codes=_get_airport_codes(conn, flight[2], uid),
        dest_codes=_get_airport_codes(conn, flight[3], uid),
    )
    if selection.get('ambiguous'):
        return {
            'ambiguous': True,
            'message': 'Multiple AeroAPI candidates require manual selection',
            'candidates': selection.get('candidates', []),
        }
    best_match = selection.get('match')

    if not best_match:
        if force: return {'error': 'No matching flight in time window'}
        return {'message': 'No matching flight'}

    print(f"DEBUG: Best match for {flight[0]} on {f_date}: {best_match.get('ident')} at {best_match.get('scheduled_out')}")

    api_std = best_match.get('scheduled_out')
    api_atd = best_match.get('actual_out') or best_match.get('actual_off')
    api_sta = best_match.get('scheduled_in')
    api_ata = best_match.get('actual_in') or best_match.get('actual_on')
    api_reg = best_match.get('registration')

    # Calculate Durations (UTC diff)
    dur_sched = _utc_text_minutes(api_std, api_sta)
    dur_actual = _utc_text_minutes(api_atd, api_ata)

    # Distance conversion: Miles -> KM
    api_dist = best_match.get('route_distance')
    if api_dist is not None:
        try:
            api_dist = int(api_dist * 1.60934)
        except:
            pass

    def _fmt_term(t):
        if t and t.isdigit(): return f"T{t}"
        return t

    api_origin_term = _fmt_term(best_match.get('terminal_origin'))
    api_dest_term = _fmt_term(best_match.get('terminal_destination'))

    api_origin_tz = best_match.get('origin', {}).get('timezone')
    api_dest_tz = best_match.get('destination', {}).get('timezone')

    api_std = to_local_str(api_std, api_origin_tz)
    api_atd = to_local_str(api_atd, api_origin_tz)
    api_sta = to_local_str(api_sta, api_dest_tz)
    api_ata = to_local_str(api_ata, api_dest_tz)

    update_fields = []
    update_values = []

    def add_update(col, val, current_val):
        if _should_write_aeroapi(col, val, current_val, force, refresh):
             update_fields.append(f"{col} = ?")
             update_values.append(val)

    add_update('std', api_std, flight[4])
    add_update('atd', api_atd, flight[5])
    add_update('sta', api_sta, flight[6])
    add_update('ata', api_ata, flight[7])

    add_update('registration', api_reg, flight[8])
    add_update('distance', api_dist, flight[11])

    add_update('duration_scheduled', dur_sched, flight[12])
    add_update('duration_actual', dur_actual, flight[13])

    # Terminals
    add_update('origin_terminal', api_origin_term, flight[14])
    add_update('dest_terminal', api_dest_term, flight[15])
    add_update('flight_class', 'Economy', flight[16])

    related_fields, related_values = collect_aeroapi_related_updates(best_match, flight, conn, uid)
    update_fields.extend(related_fields)
    update_values.extend(related_values)

    if update_fields:
        update_values.append(flight_id)
        sql = f"UPDATE flights SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?"
        update_values.append(uid)
        conn.execute(sql, update_values)
        _sync_flight_durations(conn, uid, flight_id)
    identity_update = sync_aeroapi_operating_identity(
        conn, uid, flight_id, flight[0], best_match
    )
    # This internal result is consumed by the scheduler before serialization.
    track_info = {'_track_candidate': best_match} if refresh and api_ata and best_match.get('fa_flight_id') else {}
    if not update_fields and not identity_update:
        return {'message': 'No new data or data already exists', **track_info}
    conn.commit()

    return {
        **track_info,
        'success': True,
        'fields_updated': len(update_fields) + (2 if identity_update else 0),
        'source': 'ident',
        'debug_match': best_match.get('ident'),
        'identity_update': identity_update,
    }

def _lookup_airport_readonly(icao, iata, conn, uid):
    """
    Read-only equivalent of get_or_create_airport(): resolves an existing DB airport row's
    id/timezone, or falls back to the local airportsdata package for just a timezone --
    without ever writing. Used for preview so nothing is created until the user applies.
    """
    if icao:
        row = conn.execute("SELECT id, timezone FROM airports WHERE icao_code = ? AND user_id = ?", (icao, uid)).fetchone()
        if row:
            return row[0], row[1]
    if iata:
        row = conn.execute("SELECT id, timezone FROM airports WHERE iata_code = ? AND user_id = ?", (iata, uid)).fetchone()
        if row:
            return row[0], row[1]
    info = airportsdata.load('ICAO').get(icao) if icao else None
    if not info and iata:
        info = airportsdata.load('IATA').get(iata)
    return None, (info.get('tz') if info else None)

def _schedule_remote_values(sched, conn, uid):
    """Read-only preview values from a /schedules match: just std/sta, nothing else is known."""
    _, origin_tz = _lookup_airport_readonly(sched.get('origin_icao'), sched.get('origin_iata'), conn, uid)
    _, dest_tz = _lookup_airport_readonly(sched.get('destination_icao'), sched.get('destination_iata'), conn, uid)
    return {
        'std': to_local_str(sched.get('scheduled_out'), origin_tz),
        'sta': to_local_str(sched.get('scheduled_in'), dest_tz),
    }


def select_schedule_candidate(schedules, target_date_str, conn, uid,
                              origin_codes=None, dest_codes=None):
    """Select a schedule by route and the origin's local departure date."""
    target_date = dateutil.parser.parse(target_date_str).date()
    origin_codes = {str(code).upper() for code in (origin_codes or set()) if code}
    dest_codes = {str(code).upper() for code in (dest_codes or set()) if code}
    usable = []

    for sched in schedules:
        scheduled_out = sched.get('scheduled_out')
        if not scheduled_out:
            continue
        _, origin_tz = _lookup_airport_readonly(
            sched.get('origin_icao'), sched.get('origin_iata'), conn, uid
        )
        departure_utc = _as_utc(dateutil.parser.parse(scheduled_out))
        if departure_utc.astimezone(_timezone_or_utc(origin_tz)).date() != target_date:
            continue
        usable.append(sched)

    if origin_codes and dest_codes:
        route_matches = [
            sched for sched in usable
            if ({str(sched.get('origin_iata') or '').upper(), str(sched.get('origin_icao') or '').upper()} & origin_codes)
            and ({str(sched.get('destination_iata') or '').upper(), str(sched.get('destination_icao') or '').upper()} & dest_codes)
        ]
        if route_matches:
            usable = route_matches

    return min(usable, key=lambda sched: sched.get('scheduled_out') or '') if usable else None

def build_schedule_related_diffs(sched, flight):
    """Mirrors build_aeroapi_related_diffs() but reads /schedules' flat origin/destination/ident shape."""
    diffs = []
    if not flight[2]:
        origin_label = sched.get('origin_iata') or sched.get('origin_icao')
        if origin_label:
            diffs.append({'field': 'origin_airport_id', 'label': 'Origin Airport', 'remote': origin_label, 'status': 'missing'})
    if not flight[3]:
        dest_label = sched.get('destination_iata') or sched.get('destination_icao')
        if dest_label:
            diffs.append({'field': 'dest_airport_id', 'label': 'Destination Airport', 'remote': dest_label, 'status': 'missing'})
    ident_icao = sched.get('ident_icao') or ''
    if not flight[9]:
        airline_icao, airline_iata = _preferred_airline_codes(
            flight[0], ident_icao[:3] or None
        )
        airline_label = airline_iata or airline_icao
        if airline_label:
            diffs.append({'field': 'airline_id', 'label': 'Airline', 'remote': airline_label, 'status': 'missing'})
    return diffs

def _collect_schedule_related_updates(sched, flight, conn, uid):
    """Write-capable counterpart of build_schedule_related_diffs(); mirrors
    collect_aeroapi_related_updates() -- only fills origin/dest/airline if currently empty."""
    update_fields = []
    update_values = []

    if sched.get('origin_icao') or sched.get('origin_iata'):
        aid = get_or_create_airport(sched.get('origin_icao'), sched.get('origin_iata'), conn)
        if aid and not flight[2]:
            update_fields.append("origin_airport_id = ?")
            update_values.append(aid)

    if sched.get('destination_icao') or sched.get('destination_iata'):
        aid = get_or_create_airport(sched.get('destination_icao'), sched.get('destination_iata'), conn)
        if aid and not flight[3]:
            update_fields.append("dest_airport_id = ?")
            update_values.append(aid)

    # /schedules has no separate "operator" field; derive it from the ident
    # (ICAO idents are always a 3-letter airline code, IATA idents 2-char).
    ident_icao = sched.get('ident_icao') or ''
    ident_iata = sched.get('ident_iata') or ''
    if not flight[9]:
        airline_icao, airline_iata = _preferred_airline_codes(
            flight[0], ident_icao[:3] or None
        )
        if not airline_iata and ident_iata:
            airline_iata = ident_iata[:2]
        al_id = get_or_create_airline(airline_icao, airline_iata, conn)
        if al_id:
            update_fields.append("airline_id = ?")
            update_values.append(al_id)

    return update_fields, update_values

def _decide_aeroapi_strategy(flight, conn, uid, now_utc=None):
    """
    Decide whether an AeroAPI refresh should use /flights/{ident} (precise, but hard-limited
    to 2 days out) or /schedules (coarse -- origin/dest/airline/scheduled times only -- but
    good for up to 1 year out). Returns 'ident', 'schedules', or 'schedules_then_ident'
    (timezone genuinely unknown: resolve via /schedules first, then decide).
    """
    f_date = flight[1]
    origin_tz_name = _get_airport_timezone(conn, flight[2], uid)
    now_utc = _as_utc(now_utc or datetime.now(pytz.utc))
    future_limit = now_utc + timedelta(days=2)

    if origin_tz_name and flight[4]:
        try:
            departure_utc = _timezone_or_utc(origin_tz_name).localize(dateutil.parser.parse(flight[4])).astimezone(pytz.utc)
        except Exception:
            departure_utc = None
        if departure_utc is not None:
            return 'schedules' if departure_utc > future_limit else 'ident'

    if origin_tz_name:
        # We only know the departure *date*, not the exact time, so we can bound the whole
        # local departure day but can't pinpoint the instant. If that whole day sits on one
        # side of the 2-day limit we can decide directly; if the limit falls somewhere inside
        # the day, we genuinely can't tell without the real time -- same as the unknown-tz
        # case, so resolve it via /schedules first.
        try:
            origin_tz = _timezone_or_utc(origin_tz_name)
            departure_date = dateutil.parser.parse(f_date).date()
            day_start_utc = origin_tz.localize(datetime.combine(departure_date, time.min)).astimezone(pytz.utc)
            day_end_utc = day_start_utc + timedelta(days=1)
        except Exception:
            return 'schedules_then_ident'
        if day_end_utc <= future_limit:
            return 'ident'
        if day_start_utc > future_limit:
            return 'schedules'
        return 'schedules_then_ident'

    return 'schedules_then_ident'

def _run_schedule_update(flight, f_num_clean, f_date, conn, uid, flight_id, force, refresh=False):
    """
    Coarse early update via /schedules, not limited to the 2-day future window
    (covers 3 months back / 1 year ahead). Only fills origin/dest airport, airline,
    and scheduled departure/arrival time -- no actuals, registration, or terminals,
    since /schedules doesn't carry that data.
    Returns (result_dict, matched_schedule_or_None).
    """
    airline_code, flight_num = _parse_ident_airline_flightnum(f_num_clean)
    if not airline_code or not flight_num:
        return {'error': 'Cannot parse airline/flight number for schedule lookup'}, None

    try:
        sched_list = fetch_aeroapi_schedule(airline_code, flight_num, f_date)
    except ValueError as e:
        return {'error': str(e)}, None
    except Exception:
        return {'error': 'API unexpected error'}, None

    if not sched_list:
        if force: return {'error': 'No data found in AeroAPI schedules'}, None
        return {'message': 'No schedule data found'}, None

    sched = select_schedule_candidate(
        sched_list, f_date, conn, uid,
        origin_codes=_get_airport_codes(conn, flight[2], uid),
        dest_codes=_get_airport_codes(conn, flight[3], uid),
    )
    if not sched:
        return {'error': 'No schedule found on the requested local departure date'}, None

    update_fields = []
    update_values = []

    # Origin/dest/airline follow the same "only fill if currently empty" rule as
    # collect_aeroapi_related_updates() -- these are reference fields, not force-overwritten.
    related_fields, related_values = _collect_schedule_related_updates(sched, flight, conn, uid)
    update_fields.extend(related_fields)
    update_values.extend(related_values)

    origin_aid = flight[2]
    if 'origin_airport_id = ?' in related_fields:
        origin_aid = related_values[related_fields.index('origin_airport_id = ?')]
    dest_aid = flight[3]
    if 'dest_airport_id = ?' in related_fields:
        dest_aid = related_values[related_fields.index('dest_airport_id = ?')]

    origin_tz = _get_airport_timezone(conn, origin_aid, uid)
    dest_tz = _get_airport_timezone(conn, dest_aid, uid)

    api_std = to_local_str(sched.get('scheduled_out'), origin_tz)
    api_sta = to_local_str(sched.get('scheduled_in'), dest_tz)

    if api_std and _should_write_aeroapi('std', api_std, flight[4], force, refresh):
        update_fields.append("std = ?")
        update_values.append(api_std)
    if api_sta and _should_write_aeroapi('sta', api_sta, flight[6], force, refresh):
        update_fields.append("sta = ?")
        update_values.append(api_sta)

    if update_fields:
        update_values.append(flight_id)
        sql = f"UPDATE flights SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?"
        update_values.append(uid)
        conn.execute(sql, update_values)
        _sync_flight_durations(conn, uid, flight_id)
    identity_update = sync_aeroapi_operating_identity(
        conn, uid, flight_id, flight[0], sched
    )
    if not update_fields and not identity_update:
        return {'message': 'No new data or data already exists'}, sched
    conn.commit()

    return {
        'success': True,
        'fields_updated': len(update_fields) + (2 if identity_update else 0),
        'source': 'schedules',
        'debug_match': sched.get('ident'),
        'identity_update': identity_update,
    }, sched

def update_single_flight_from_aeroapi(flight_id, force=False, refresh=False):
    """force: overwrite everything AeroAPI returns (manual button).
    refresh: scheduled jobs -- also replace AEROAPI_REFRESH_FIELDS that changed."""
    conn = database.get_db()
    uid = g.user['id']
    flight = _load_flight_for_aeroapi(conn, uid, flight_id)

    if not flight:
        return {'error': 'Flight not found'}

    f_num = flight[0]
    f_date = flight[1]

    if not f_num or not f_date:
        return {'error': 'Missing flight number or date'}

    # Strategy: Always fetch if forced, OR if missing critical data
    is_missing_data = not (flight[4] and flight[5] and flight[8])
    if not force and not refresh and not is_missing_data:
        return {'message': 'Skipped, data exists'}

    f_num_clean = f_num.replace(' ', '')
    strategy = _decide_aeroapi_strategy(flight, conn, uid)

    if strategy == 'ident':
        origin_tz_name = _get_airport_timezone(conn, flight[2], uid)
        return _run_ident_update(flight, f_num_clean, f_date, origin_tz_name, conn, uid, flight_id, force, refresh)

    if strategy == 'schedules':
        result, _sched = _run_schedule_update(flight, f_num_clean, f_date, conn, uid, flight_id, force, refresh)
        return result

    # 'schedules_then_ident': timezone genuinely unknown (no origin airport on file yet) --
    # resolve origin/dest/airline/times via /schedules first, then use that real
    # scheduled_out to decide whether it's now worth also running the precise
    # /flights/{ident} pass.
    sched_result, sched = _run_schedule_update(flight, f_num_clean, f_date, conn, uid, flight_id, force, refresh)
    if not sched:
        return sched_result

    sched_out = sched.get('scheduled_out')
    if not sched_out:
        return sched_result

    try:
        sched_departure_utc = _as_utc(dateutil.parser.parse(sched_out))
    except Exception:
        return sched_result

    if sched_departure_utc > datetime.now(pytz.utc) + timedelta(days=2):
        return sched_result

    # Now confirmed within 2 days -- layer the precise ident-based pass on top.
    flight = _load_flight_for_aeroapi(conn, uid, flight_id)
    new_origin_tz_name = _get_airport_timezone(conn, flight[2], uid)
    ident_result = _run_ident_update(flight, f_num_clean, f_date, new_origin_tz_name, conn, uid, flight_id, force, refresh)

    if ident_result.get('success'):
        return {
            'success': True,
            'fields_updated': sched_result.get('fields_updated', 0) + ident_result.get('fields_updated', 0),
            'source': 'schedules+ident',
            **({'_track_candidate': ident_result['_track_candidate']} if '_track_candidate' in ident_result else {}),
            'debug_match': ident_result.get('debug_match'),
        }
    return sched_result

def _load_flight_for_aeroapi(conn, uid, flight_id):
    cur = conn.execute("SELECT flight_number, date, origin_airport_id, dest_airport_id, std, atd, sta, ata, registration, airline_id, aircraft_model_id, distance, duration_scheduled, duration_actual, origin_terminal, dest_terminal, flight_class FROM flights WHERE id = ? AND user_id = ?", (flight_id, uid))
    return cur.fetchone()

def _local_aeroapi_values(flight):
    return {
        'std': flight[4],
        'atd': flight[5],
        'sta': flight[6],
        'ata': flight[7],
        'registration': flight[8],
        'distance': flight[11],
        'duration_scheduled': flight[12],
        'duration_actual': flight[13],
        'origin_terminal': flight[14],
        'dest_terminal': flight[15],
        'flight_class': flight[16],
    }

def _format_aeroapi_terminal(t):
    if t and str(t).isdigit():
        return f"T{t}"
    return t

def _resolve_aeroapi_selection_for_flight(flight, conn, uid, selected_candidate_index=None):
    f_num = flight[0]
    f_date = flight[1]

    if not f_num or not f_date:
        raise ValueError('Missing flight number or date')

    origin_tz_name = _get_airport_timezone(conn, flight[2], uid)
    if origin_tz_name:
        start_window, end_window = build_aeroapi_departure_day_window(f_date, origin_tz_name)
    else:
        start_window, end_window = build_aeroapi_unknown_timezone_window(f_date)
    raw_flights = _fetch_aeroapi_data_for_flight(
        flight, conn, uid, start_window, end_window
    )
    if not raw_flights:
        raise ValueError('No data found in AeroAPI')

    selection = select_aeroapi_candidate(
        raw_flights,
        f_date,
        origin_tz_name,
        existing_std=flight[4],
        origin_codes=_get_airport_codes(conn, flight[2], uid),
        dest_codes=_get_airport_codes(conn, flight[3], uid),
        selected_candidate_index=selected_candidate_index,
    )
    if selection.get('ambiguous'):
        return selection
    if not selection.get('match'):
        raise ValueError('No matching flight in time window')
    return selection

def _find_aeroapi_match_for_flight(flight, conn, uid, selected_candidate_index=None):
    selection = _resolve_aeroapi_selection_for_flight(flight, conn, uid, selected_candidate_index)
    if selection.get('ambiguous'):
        raise ValueError('Multiple AeroAPI candidates require manual selection')
    return selection['match']

def _aeroapi_remote_values(best_match):
    api_std = best_match.get('scheduled_out')
    api_atd = best_match.get('actual_out') or best_match.get('actual_off')
    api_sta = best_match.get('scheduled_in')
    api_ata = best_match.get('actual_in') or best_match.get('actual_on')
    api_origin_tz = best_match.get('origin', {}).get('timezone')
    api_dest_tz = best_match.get('destination', {}).get('timezone')

    def to_local_str(utc_str, tz_name):
        if not utc_str:
            return None
        try:
            dt_utc = dateutil.parser.parse(utc_str)
            if tz_name:
                try:
                    return dt_utc.astimezone(pytz.timezone(tz_name)).strftime('%Y-%m-%d %H:%M:%S')
                except Exception:
                    return dt_utc.strftime('%Y-%m-%d %H:%M:%S')
            return dt_utc.strftime('%Y-%m-%d %H:%M:%S')
        except Exception:
            return utc_str

    dur_sched = _utc_text_minutes(api_std, api_sta)
    dur_actual = _utc_text_minutes(api_atd, api_ata)

    api_dist = best_match.get('route_distance')
    if api_dist is not None:
        try:
            api_dist = int(api_dist * 1.60934)
        except Exception:
            pass

    return {
        'std': to_local_str(api_std, api_origin_tz),
        'atd': to_local_str(api_atd, api_origin_tz),
        'sta': to_local_str(api_sta, api_dest_tz),
        'ata': to_local_str(api_ata, api_dest_tz),
        'registration': best_match.get('registration'),
        'distance': api_dist,
        'duration_scheduled': dur_sched,
        'duration_actual': dur_actual,
        'origin_terminal': _format_aeroapi_terminal(best_match.get('terminal_origin')),
        'dest_terminal': _format_aeroapi_terminal(best_match.get('terminal_destination')),
    }

_ensure_terminal_in_db = flight_integration.add_airport_terminal

# Fields the scheduled jobs take from AeroAPI even when already set: the airline can
# retime a flight or change its terminal/aircraft after the booking. Airports and the
# airline are never replaced this way -- a mismatch there means a wrong match.
AEROAPI_REFRESH_FIELDS = ('std', 'sta', 'duration_scheduled', 'origin_terminal', 'dest_terminal', 'registration')


def _aeroapi_value_differs(new, current):
    def norm(value):
        return str(value).replace('T', ' ')[:19].strip() if value is not None else ''
    return norm(new) != norm(current)


def _should_write_aeroapi(col, new, current, force, refresh):
    if new is None:
        return False
    if force or not current:
        return True
    return refresh and col in AEROAPI_REFRESH_FIELDS and _aeroapi_value_differs(new, current)


def collect_aeroapi_related_updates(best_match, flight, conn, uid):
    update_fields = []
    update_values = []

    api_origin_code = best_match.get('origin', {}).get('code')
    api_dest_code = best_match.get('destination', {}).get('code')
    api_origin_term = _format_aeroapi_terminal(best_match.get('terminal_origin'))
    api_dest_term = _format_aeroapi_terminal(best_match.get('terminal_destination'))

    if api_origin_code:
        aid = get_or_create_airport(api_origin_code, None, conn)
        if aid:
            if not flight[2]:
                update_fields.append("origin_airport_id = ?")
                update_values.append(aid)
            _ensure_terminal_in_db(conn, uid, flight[2] if flight[2] else aid, api_origin_term)
            # A terminal already on the flight (e.g. from the booking) belongs to this airport too.
            stored = flight[14] if len(flight) > 14 else None
            if stored and stored != api_origin_term:
                _ensure_terminal_in_db(conn, uid, flight[2] if flight[2] else aid, stored)

    if api_dest_code:
        aid = get_or_create_airport(api_dest_code, None, conn)
        if aid:
            if not flight[3]:
                update_fields.append("dest_airport_id = ?")
                update_values.append(aid)
            _ensure_terminal_in_db(conn, uid, flight[3] if flight[3] else aid, api_dest_term)
            # A terminal already on the flight (e.g. from the booking) belongs to this airport too.
            stored = flight[15] if len(flight) > 15 else None
            if stored and stored != api_dest_term:
                _ensure_terminal_in_db(conn, uid, flight[3] if flight[3] else aid, stored)

    api_airline = best_match.get('operator')
    if not flight[9]:
        airline_icao, airline_iata = _preferred_airline_codes(flight[0], api_airline)
        al_id = get_or_create_airline(airline_icao, airline_iata, conn)
        if al_id:
            update_fields.append("airline_id = ?")
            update_values.append(al_id)

    return update_fields, update_values

def build_aeroapi_related_diffs(best_match, flight):
    diffs = []
    origin = best_match.get('origin') or {}
    dest = best_match.get('destination') or {}

    if not flight[2]:
        origin_label = origin.get('code_iata') or origin.get('code')
        if origin_label:
            diffs.append({
                'field': 'origin_airport_id',
                'label': 'Origin Airport',
                'remote': origin_label,
                'status': 'missing',
            })

    if not flight[3]:
        dest_label = dest.get('code_iata') or dest.get('code')
        if dest_label:
            diffs.append({
                'field': 'dest_airport_id',
                'label': 'Destination Airport',
                'remote': dest_label,
                'status': 'missing',
            })

    if not flight[9]:
        airline_icao, airline_iata = _preferred_airline_codes(flight[0], best_match.get('operator'))
        airline_label = airline_iata or airline_icao
    else:
        airline_label = None
    if airline_label:
        diffs.append({
            'field': 'airline_id',
            'label': 'Airline',
            'remote': airline_label,
            'status': 'missing',
        })

    return diffs

def _build_ident_preview(flight, conn, uid, selected_candidate_index=None):
    try:
        selection = _resolve_aeroapi_selection_for_flight(flight, conn, uid, selected_candidate_index)
    except ValueError as e:
        return {'error': str(e)}
    if selection.get('ambiguous'):
        return {
            'ambiguous': True,
            'message': 'Multiple AeroAPI candidates require manual selection',
            'candidates': selection.get('candidates', []),
        }

    best_match = selection['match']
    local_values = _local_aeroapi_values(flight)
    remote_values = _aeroapi_remote_values(best_match)
    if _is_empty_value(local_values.get('flight_class')):
        remote_values['flight_class'] = 'Economy'
    return {
        'success': True,
        'source': 'ident',
        'debug_match': best_match.get('ident'),
        'candidate_index': selection.get('candidate_index'),
        'local': local_values,
        'remote': remote_values,
        'diffs': build_aeroapi_field_diffs(local_values, remote_values),
        'related_diffs': build_aeroapi_related_diffs(best_match, flight),
        'origin_airport_id': flight[2],
        'dest_airport_id': flight[3],
    }

def _build_schedule_preview(flight, conn, uid, f_num, f_date):
    f_num_clean = f_num.replace(' ', '')
    airline_code, flight_num = _parse_ident_airline_flightnum(f_num_clean)
    if not airline_code or not flight_num:
        return {'error': 'Cannot parse airline/flight number for schedule lookup'}, None
    try:
        sched_list = fetch_aeroapi_schedule(airline_code, flight_num, f_date)
    except ValueError as e:
        return {'error': str(e)}, None
    except Exception:
        return {'error': 'API unexpected error'}, None
    if not sched_list:
        return {'error': 'No schedule data found (this flight may not operate on this date)'}, None

    sched = select_schedule_candidate(
        sched_list, f_date, conn, uid,
        origin_codes=_get_airport_codes(conn, flight[2], uid),
        dest_codes=_get_airport_codes(conn, flight[3], uid),
    )
    if not sched:
        return {'error': 'No schedule found on the requested local departure date'}, None
    local_values = _local_aeroapi_values(flight)
    remote_values = _schedule_remote_values(sched, conn, uid)
    return {
        'success': True,
        'source': 'schedules',
        'debug_match': sched.get('ident'),
        'local': local_values,
        'remote': remote_values,
        'diffs': build_aeroapi_field_diffs(local_values, remote_values),
        'related_diffs': build_schedule_related_diffs(sched, flight),
        'origin_airport_id': flight[2],
        'dest_airport_id': flight[3],
    }, sched

def _build_aeroapi_preview(flight_id, selected_candidate_index=None):
    conn = database.get_db()
    uid = g.user['id']
    flight = _load_flight_for_aeroapi(conn, uid, flight_id)
    if not flight:
        return {'error': 'Flight not found'}

    f_num = flight[0]
    f_date = flight[1]
    if not f_num or not f_date:
        return {'error': 'Missing flight number or date'}

    strategy = _decide_aeroapi_strategy(flight, conn, uid)

    if strategy == 'ident':
        return _build_ident_preview(flight, conn, uid, selected_candidate_index)

    if strategy == 'schedules':
        preview, _sched = _build_schedule_preview(flight, conn, uid, f_num, f_date)
        return preview

    # 'schedules_then_ident': timezone unknown -- check /schedules first to learn the real
    # scheduled_out; if that lands within 2 days, prefer the richer /flights/{ident} preview.
    sched_preview, sched = _build_schedule_preview(flight, conn, uid, f_num, f_date)
    if not sched:
        return sched_preview

    sched_out = sched.get('scheduled_out')
    if sched_out:
        try:
            if _as_utc(dateutil.parser.parse(sched_out)) <= datetime.now(pytz.utc) + timedelta(days=2):
                ident_preview = _build_ident_preview(flight, conn, uid, selected_candidate_index)
                if ident_preview.get('success') or ident_preview.get('ambiguous'):
                    return ident_preview
        except Exception:
            pass

    return sched_preview

import pycountry
import traceback

@app.route('/api/flights/<int:flight_id>/update_aeroapi', methods=['POST'])
@login_required
def update_flight_aeroapi(flight_id):
    try:
        result = update_single_flight_from_aeroapi(flight_id, force=True)
        if result.get('success'):
            safely_schedule_flight_aeroapi_jobs(database.get_db(), g.user['id'], flight_id)
        return jsonify(result)
    except Exception as e:
        traceback.print_exc()
        return safe_jsonify_error(e)

@app.route('/api/flights/<int:flight_id>/aeroapi_preview', methods=['POST'])
@login_required
def preview_flight_aeroapi(flight_id):
    try:
        data = request.json or {}
        return jsonify(_build_aeroapi_preview(flight_id, data.get('candidate_index')))
    except Exception as e:
        traceback.print_exc()
        return safe_jsonify_error(e)

@app.route('/api/flights/<int:flight_id>/aeroapi_apply', methods=['POST'])
@login_required
def apply_flight_aeroapi(flight_id):
    try:
        data = request.json or {}
        selected_fields = [
            field for field in data.get('fields', [])
            if field in AEROAPI_CONFIRM_FIELD_NAMES
        ]

        preview = _build_aeroapi_preview(flight_id, data.get('candidate_index'))
        if preview.get('error'):
            return jsonify(preview)

        remote_values = preview['remote']
        update_fields = []
        update_values = []
        for field in selected_fields:
            value = remote_values.get(field)
            if value is not None:
                update_fields.append(f"{field} = ?")
                update_values.append(value)

        conn = database.get_db()
        uid = g.user['id']
        if 'origin_terminal' in selected_fields:
            _ensure_terminal_in_db(conn, uid, preview.get('origin_airport_id'), remote_values.get('origin_terminal'))
        if 'dest_terminal' in selected_fields:
            _ensure_terminal_in_db(conn, uid, preview.get('dest_airport_id'), remote_values.get('dest_terminal'))

        flight = _load_flight_for_aeroapi(conn, uid, flight_id)

        if preview.get('source') == 'schedules':
            f_num_clean = (flight[0] or '').replace(' ', '')
            airline_code, flight_num = _parse_ident_airline_flightnum(f_num_clean)
            try:
                sched_list = fetch_aeroapi_schedule(airline_code, flight_num, flight[1]) if airline_code and flight_num else []
            except ValueError as e:
                return {'error': str(e)}
            if not sched_list:
                return {'error': 'No schedule data found (this flight may not operate on this date)'}
            sched = select_schedule_candidate(
                sched_list, flight[1], conn, uid,
                origin_codes=_get_airport_codes(conn, flight[2], uid),
                dest_codes=_get_airport_codes(conn, flight[3], uid),
            )
            if not sched:
                return {'error': 'No schedule found on the requested local departure date'}
            related_fields, related_values = _collect_schedule_related_updates(sched, flight, conn, uid)
        else:
            try:
                selection = _resolve_aeroapi_selection_for_flight(flight, conn, uid, data.get('candidate_index'))
            except ValueError as e:
                return {'error': str(e)}
            if selection.get('ambiguous'):
                return {
                    'ambiguous': True,
                    'message': 'Multiple AeroAPI candidates require manual selection',
                    'candidates': selection.get('candidates', []),
                }
            related_fields, related_values = collect_aeroapi_related_updates(selection['match'], flight, conn, uid)
        update_fields.extend(related_fields)
        update_values.extend(related_values)

        if not update_fields:
            return jsonify({'message': 'No selected AeroAPI values available', 'fields_updated': 0})

        update_values.extend([flight_id, uid])
        conn.execute(f"UPDATE flights SET {', '.join(update_fields)} WHERE id = ? AND user_id = ?", update_values)
        _sync_flight_durations(conn, uid, flight_id)
        conn.commit()
        safely_schedule_flight_aeroapi_jobs(conn, uid, flight_id)
        return jsonify({'success': True, 'fields_updated': len(update_fields), 'fields': selected_fields})
    except Exception as e:
        traceback.print_exc()
        return safe_jsonify_error(e)

@app.route('/api/flights/update_aeroapi_missing', methods=['POST'])
@login_required
def update_missing_flights_aeroapi():
    conn = database.get_db()
    cur = conn.execute('''
        SELECT id FROM flights 
        WHERE (std IS NULL OR atd IS NULL OR registration IS NULL OR registration = '')
        AND flight_number IS NOT NULL AND date IS NOT NULL
        AND user_id = ?
    ''', (g.user['id'],))
    rows = cur.fetchall()
    
    updated_count = 0
    errors = []
    
    for row in rows:
        fid = row[0]
        res = update_single_flight_from_aeroapi(fid, force=False)
        if res.get('success'):
            safely_schedule_flight_aeroapi_jobs(conn, g.user['id'], fid)
            updated_count += 1
        elif res.get('error'):
            pass # Silent fail for bulk? Or log?
            # errors.append(f"Flight {fid}: {res['error']}")
            
    return jsonify({'updated': updated_count, 'total_candidates': len(rows)})

def _flight_has_actual_arrival(conn, uid, flight_id):
    row = conn.execute("SELECT ata FROM flights WHERE id = ? AND user_id = ?", (flight_id, uid)).fetchone()
    return bool(row and row[0])

def _load_user_for_job(uid):
    conn = database.get_users_db()
    try:
        return conn.execute('SELECT * FROM users WHERE id = ?', (uid,)).fetchone()
    finally:
        conn.close()

def _finish_aeroapi_job(conn, job_id, status, attempt_count, summary=None, error=None, next_run_at=None):
    if next_run_at:
        conn.execute("""
            UPDATE flight_aeroapi_jobs
            SET status = ?, attempt_count = ?, last_result_summary = ?, last_error = ?, run_at_utc = ?
            WHERE id = ?
        """, (status, attempt_count, summary, error, _mysql_datetime(next_run_at), job_id))
    else:
        conn.execute("""
            UPDATE flight_aeroapi_jobs
            SET status = ?, attempt_count = ?, last_result_summary = ?, last_error = ?
            WHERE id = ?
        """, (status, attempt_count, summary, error, job_id))

def recover_interrupted_aeroapi_jobs(conn):
    """Give jobs cut off by a restart another try, but never one that keeps failing."""
    # The database clock wrote updated_at, so it also measures the age.
    return conn.execute("""
        UPDATE flight_aeroapi_jobs
        SET status = CASE WHEN attempt_count < 4 THEN 'retry' ELSE 'failed' END,
            last_error = 'Interrupted before it finished'
        WHERE status = 'running' AND TIMESTAMPDIFF(MINUTE, updated_at, NOW()) >= ?
    """, (data_quality.STUCK_MINUTES,)).rowcount


def run_due_aeroapi_jobs(limit=10, now_utc=None):
    conn = database.get_db()
    now_utc = _as_utc(now_utc or datetime.now(pytz.utc))
    try:
        reconciled = reconcile_aeroapi_jobs(conn, now_utc)
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("AeroAPI schedule repair failed, continuing with existing jobs")
        reconciled = None
    try:
        recover_interrupted_aeroapi_jobs(conn)
        conn.commit()
    except Exception:
        conn.rollback()
        app.logger.exception("Interrupted AeroAPI jobs could not be recovered")
    cur = conn.execute("""
        SELECT id, user_id, flight_id, job_type, attempt_count
        FROM flight_aeroapi_jobs
        WHERE status IN ('pending', 'retry') AND run_at_utc <= ?
        ORDER BY run_at_utc ASC
        LIMIT ?
    """, (_mysql_datetime(now_utc), int(limit)))
    rows = cur.fetchall()
    processed = 0
    updated = 0
    manual_required = 0
    retried = 0
    failed = 0

    previous_user = getattr(g, 'user', None)
    try:
        for row in rows:
            job_id, uid, flight_id, job_type, attempt_count = row
            attempt_count = (attempt_count or 0) + 1
            claimed = conn.execute("""
                UPDATE flight_aeroapi_jobs SET status = 'running', attempt_count = ?
                WHERE id = ? AND status IN ('pending', 'retry') AND run_at_utc <= ?
            """, (attempt_count, job_id, _mysql_datetime(now_utc))).rowcount
            conn.commit()
            if not claimed:
                continue

            user = _load_user_for_job(uid)
            if not user:
                _finish_aeroapi_job(conn, job_id, 'failed', attempt_count, error='User not found')
                conn.commit()
                failed += 1
                processed += 1
                continue

            g.user = user
            before = flight_integration.flight_snapshot(conn, uid, flight_id)
            # Jobs refresh schedule/terminal/registration changes too; everTravel reads them as change events.
            result = update_single_flight_from_aeroapi(flight_id, force=False, refresh=True)
            track_candidate = result.pop('_track_candidate', None)
            summary = json.dumps(result, ensure_ascii=False)[:2000]
            if result.get('success') and before is not None:
                try:
                    flight_integration.record_change(conn, uid, flight_id, before, 'aeroapi_filled')
                except Exception as e:
                    print(f"flight event error for flight {flight_id}: {e}")

            if result.get('ambiguous'):
                _finish_aeroapi_job(conn, job_id, 'manual_required', attempt_count, summary=summary, error=result.get('message'))
                manual_required += 1
            elif result.get('error'):
                _finish_aeroapi_job(conn, job_id, 'failed', attempt_count, summary=summary, error=result.get('error'))
                failed += 1
            elif job_type == 'post_arrival_fill' and not _flight_has_actual_arrival(conn, uid, flight_id):
                if attempt_count >= 8:
                    _finish_aeroapi_job(conn, job_id, 'manual_required', attempt_count, summary=summary, error='Actual arrival still missing after retry limit')
                    manual_required += 1
                else:
                    _finish_aeroapi_job(
                        conn,
                        job_id,
                        'retry',
                        attempt_count,
                        summary=summary,
                        error='Actual arrival not available yet',
                        next_run_at=next_post_arrival_retry_at(now_utc, attempt_count),
                    )
                    retried += 1
            else:
                if result.get('success'):
                    schedule_flight_aeroapi_jobs(conn, uid, flight_id)
                _finish_aeroapi_job(conn, job_id, 'done', attempt_count, summary=summary)
                if result.get('success'):
                    updated += 1
            conn.commit()
            if job_type == 'post_arrival_fill' and track_candidate:
                _archive_arrival_track(uid, flight_id, track_candidate)
            processed += 1
    finally:
        g.user = previous_user

    return {
        'reconciled': reconciled,
        'processed': processed,
        'updated': updated,
        'manual_required': manual_required,
        'retried': retried,
        'failed': failed,
    }

@app.route('/api/internal/aeroapi_jobs/run', methods=['POST'])
@csrf.exempt
@limiter.exempt
def run_internal_aeroapi_jobs():
    if not _internal_bearer_token_matches():
        return jsonify({'ok': False, 'error': 'unauthorized'}), 401
    data = request.get_json(silent=True) or {}
    try:
        limit = int(data.get('limit') or 10)
    except (TypeError, ValueError):
        limit = 10
    return jsonify({'ok': True, **run_due_aeroapi_jobs(limit=max(1, min(limit, 50)))})

# --- Weather API ---

@app.route('/api/weather/metar/<icao>', methods=['GET'])
@login_required
def get_weather_metar(icao):
    """Return current METAR weather for an airport by ICAO code."""
    data = weather.fetch_metar(icao)
    if data is None:
        return jsonify({'error': 'Weather data unavailable', 'icao': icao.upper()}), 404
    return jsonify(data)

if __name__ == '__main__':
    debug_mode = os.environ.get('FLASK_DEBUG', 'false').lower() == 'true'
    app.run(debug=debug_mode, port=5000)
