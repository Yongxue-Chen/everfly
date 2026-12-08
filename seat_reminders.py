"""Find incomplete seats at the two reminder points using airport-local times."""
from datetime import datetime, timedelta, timezone

import pytz


PRE_DEPARTURE_WINDOW = timedelta(hours=1)
POST_ARRIVAL_WINDOW = timedelta(hours=12)
PHASES = ('pre_departure', 'post_arrival')
SEAT_TYPES = ('Window', 'Aisle', 'Middle')


def _utc_timestamp(value, airport_timezone):
    if not value:
        return None
    try:
        # Python 3.9's fromisoformat needs an explicit UTC offset instead of Z.
        stamp = datetime.fromisoformat(value.strip().replace('Z', '+00:00'))
        if len(value.strip()) <= 10:
            return None
        if stamp.tzinfo is None:
            if not airport_timezone:
                return None
            stamp = pytz.timezone(airport_timezone).localize(stamp, is_dst=None)
        return stamp.astimezone(timezone.utc)
    except (ValueError, pytz.UnknownTimeZoneError, pytz.InvalidTimeError):
        return None


def due_reminders(conn, user_id, now):
    rows = conn.execute("""
        SELECT f.id, f.date, f.flight_number, f.std, f.dep_time_scheduled,
               f.atd, f.dep_time_actual, f.ata, f.arr_time_actual,
               origin.timezone, dest.timezone, origin.iata_code, dest.iata_code,
               f.seat_number, f.seat_type, pre.phase, post.phase
        FROM flights f
        LEFT JOIN airports origin ON origin.id = f.origin_airport_id AND origin.user_id = f.user_id
        LEFT JOIN airports dest ON dest.id = f.dest_airport_id AND dest.user_id = f.user_id
        LEFT JOIN flight_seat_reminders pre ON pre.user_id = f.user_id AND pre.flight_id = f.id
            AND pre.flight_date = f.date AND pre.flight_number = f.flight_number AND pre.phase = 'pre_departure'
        LEFT JOIN flight_seat_reminders post ON post.user_id = f.user_id AND post.flight_id = f.id
            AND post.flight_date = f.date AND post.flight_number = f.flight_number AND post.phase = 'post_arrival'
        WHERE f.user_id = ? AND f.date BETWEEN ? AND ?
          AND (NULLIF(TRIM(f.seat_number), '') IS NULL OR NULLIF(TRIM(f.seat_type), '') IS NULL)
          AND (pre.phase IS NULL OR post.phase IS NULL)
    """, (user_id, (now.date() - timedelta(days=3)).isoformat(),
          (now.date() + timedelta(days=2)).isoformat())).fetchall()

    due = []
    for (flight_id, date, number, std, legacy_std, atd, legacy_atd, ata, legacy_ata,
         origin_tz, dest_tz, origin, destination, seat_number, seat_type, pre_sent, post_sent) in rows:
        arrival = _utc_timestamp(ata, dest_tz) or _utc_timestamp(legacy_ata, dest_tz)
        departure = _utc_timestamp(std, origin_tz) or _utc_timestamp(legacy_std, origin_tz)
        if arrival and now - POST_ARRIVAL_WINDOW <= arrival <= now and not post_sent:
            phase, event_time = 'post_arrival', arrival
        elif (departure and now < departure <= now + PRE_DEPARTURE_WINDOW and not pre_sent
              and not (ata or legacy_ata or atd or legacy_atd)):
            phase, event_time = 'pre_departure', departure
        else:
            continue
        missing = [key for key, value in (('seat_number', seat_number), ('seat_type', seat_type))
                   if not (value or '').strip()]
        due.append((event_time, flight_id, {
            'flight_id': flight_id, 'date': date, 'flight_number': number, 'phase': phase,
            'origin': origin, 'destination': destination, 'missing': missing,
        }))
    return [reminder for _, _, reminder in sorted(due)[:10]]


def mark_sent(conn, user_id, flight_id, date, number, phase):
    # Repeating an acknowledgement is safe. Rebooking the same id creates a new key.
    conn.execute("""
        INSERT INTO flight_seat_reminders (user_id, flight_id, flight_date, flight_number, phase)
        SELECT user_id, id, date, flight_number, ?
        FROM flights WHERE user_id = ? AND id = ? AND date = ? AND flight_number = ?
        ON DUPLICATE KEY UPDATE sent_at = flight_seat_reminders.sent_at
    """, (phase, user_id, flight_id, date, number))
