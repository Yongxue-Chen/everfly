"""Find due flight and seat reminders using airport-local times."""
from datetime import datetime, timedelta, timezone

import pytz


PRE_DEPARTURE_WINDOW = timedelta(hours=1)
FLIGHT_BRIEF_WINDOW = timedelta(hours=3)
POST_ARRIVAL_WINDOW = timedelta(hours=12)
PHASES = ('pre_departure', 'post_arrival', 'flight_departure')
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


def _local_display(stamp, airport_timezone):
    if stamp is None:
        return None
    try:
        return stamp.astimezone(pytz.timezone(airport_timezone)).strftime('%Y-%m-%d %H:%M')
    except pytz.UnknownTimeZoneError:
        return stamp.strftime('%Y-%m-%d %H:%M UTC')


def due_reminders(conn, user_id, now, include_departure=False):
    rows = conn.execute("""
        SELECT f.id, f.date, f.flight_number, f.std, f.dep_time_scheduled,
               f.atd, f.dep_time_actual, f.ata, f.arr_time_actual,
               origin.timezone, dest.timezone, origin.iata_code, dest.iata_code,
               f.seat_number, f.seat_type, pre.phase, post.phase, brief.phase,
               f.sta, f.arr_time_scheduled, f.origin_terminal, f.dest_terminal
        FROM flights f
        LEFT JOIN airports origin ON origin.id = f.origin_airport_id AND origin.user_id = f.user_id
        LEFT JOIN airports dest ON dest.id = f.dest_airport_id AND dest.user_id = f.user_id
        LEFT JOIN flight_seat_reminders pre ON pre.user_id = f.user_id AND pre.flight_id = f.id
            AND pre.flight_date = f.date AND pre.flight_number = f.flight_number AND pre.phase = 'pre_departure'
        LEFT JOIN flight_seat_reminders post ON post.user_id = f.user_id AND post.flight_id = f.id
            AND post.flight_date = f.date AND post.flight_number = f.flight_number AND post.phase = 'post_arrival'
        LEFT JOIN flight_seat_reminders brief ON brief.user_id = f.user_id AND brief.flight_id = f.id
            AND brief.flight_date = f.date AND brief.flight_number = f.flight_number AND brief.phase = 'flight_departure'
        WHERE f.user_id = ? AND f.date BETWEEN ? AND ?
          AND ((? AND brief.phase IS NULL) OR (
              (NULLIF(TRIM(f.seat_number), '') IS NULL OR NULLIF(TRIM(f.seat_type), '') IS NULL)
              AND (pre.phase IS NULL OR post.phase IS NULL)))
    """, (user_id, (now.date() - timedelta(days=3)).isoformat(),
          (now.date() + timedelta(days=2)).isoformat(), include_departure)).fetchall()

    due = []
    for (flight_id, date, number, std, legacy_std, atd, legacy_atd, ata, legacy_ata,
         origin_tz, dest_tz, origin, destination, seat_number, seat_type, pre_sent, post_sent, brief_sent,
         sta, legacy_sta, origin_terminal, dest_terminal) in rows:
        arrival = _utc_timestamp(ata, dest_tz) or _utc_timestamp(legacy_ata, dest_tz)
        departure = _utc_timestamp(std, origin_tz) or _utc_timestamp(legacy_std, origin_tz)
        missing = [key for key, value in (('seat_number', seat_number), ('seat_type', seat_type))
                   if not (value or '').strip()]
        has_departed = any((ata, legacy_ata, atd, legacy_atd))
        if missing and arrival and now - POST_ARRIVAL_WINDOW <= arrival <= now and not post_sent:
            phase, event_time = 'post_arrival', arrival
        elif (missing and departure and now < departure <= now + PRE_DEPARTURE_WINDOW
              and not pre_sent and not has_departed):
            phase, event_time = 'pre_departure', departure
        elif (include_departure and departure and not brief_sent and not has_departed
              and PRE_DEPARTURE_WINDOW < departure - now <= FLIGHT_BRIEF_WINDOW):
            phase, event_time = 'flight_departure', departure
        else:
            continue
        reminder = {
            'flight_id': flight_id, 'date': date, 'flight_number': number, 'phase': phase,
            'origin': origin, 'destination': destination, 'missing': missing,
        }
        if phase == 'flight_departure':
            scheduled_arrival = _utc_timestamp(sta, dest_tz) or _utc_timestamp(legacy_sta, dest_tz)
            reminder.update(departure_local=_local_display(departure, origin_tz),
                            arrival_local=_local_display(scheduled_arrival, dest_tz),
                            origin_terminal=origin_terminal, dest_terminal=dest_terminal)
        due.append((event_time, flight_id, reminder))
    return [reminder for _, _, reminder in sorted(due)[:10]]


def mark_sent(conn, user_id, flight_id, date, number, phase):
    # Repeating an acknowledgement is safe. Rebooking the same id creates a new key.
    conn.execute("""
        INSERT INTO flight_seat_reminders (user_id, flight_id, flight_date, flight_number, phase)
        SELECT user_id, id, date, flight_number, ?
        FROM flights WHERE user_id = ? AND id = ? AND date = ? AND flight_number = ?
        ON DUPLICATE KEY UPDATE sent_at = flight_seat_reminders.sent_at
    """, (phase, user_id, flight_id, date, number))
