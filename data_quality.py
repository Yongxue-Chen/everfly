"""Checks that find records which contradict themselves or miss information.

Everything is derived from the stored rows on each read. Nothing is changed and
no external service is called.

Levels: 'problem' is a contradiction that is probably wrong, 'missing' is something a
record of its kind should have, and 'optional' is only nice to know.
"""
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
import re

import flight_tracks

LEVELS = ('problem', 'missing', 'optional')

# Limits are deliberately wide: a check that cries wolf stops being read.
EARLY_MINUTES = 3 * 60
LATE_MINUTES = 24 * 60
MAX_AVERAGE_KMH = 1150
MIN_AVERAGE_KMH = 150
SHORT_FLIGHT_KM = 300
UNRECORDED_TRIP_KM = 800
TIMEZONE_HOURS = 3.5
STUCK_MINUTES = 60

TIMES = (('std', 'origin', 'scheduled departure'), ('sta', 'dest', 'scheduled arrival'),
         ('atd', 'origin', 'actual departure'), ('ata', 'dest', 'actual arrival'))


def issue(level, code, text):
    return {'level': level, 'code': code, 'text': text}


def blank(value):
    return value is None or not str(value).strip()


def ordered(issues):
    return sorted(issues, key=lambda found: LEVELS.index(found['level']))


def _span(minutes):
    hours, rest = divmod(round(minutes), 60)
    return ' '.join(part for part in (hours and f'{hours}h', rest and f'{rest}m') if part) or '0m'


def flight_issues(flight, now, several_terminals=()):
    """Issues visible from one flight alone.

    several_terminals: ids of airports known to have more than one terminal, the only
    ones where a missing terminal says anything.
    """
    found = []
    problem = lambda code, text: found.append(issue('problem', code, text))
    missing = lambda code, text: found.append(issue('missing', code, text))
    optional = lambda code, text: found.append(issue('optional', code, text))
    done = flight_tracks.completed(flight, now)

    date = str(flight.get('date') or '')
    try:
        valid_date = datetime.strptime(date, '%Y-%m-%d').strftime('%Y-%m-%d') == date
    except ValueError:
        valid_date = False
    if not valid_date:
        missing('date', 'No valid date')
    if blank(flight.get('flight_number')):
        missing('flight_number', 'No flight number')
    if not flight.get('airline_id'):
        missing('airline', 'No airline')
    for side, label in (('origin', 'departure'), ('dest', 'arrival')):
        if not flight.get(f'{side}_airport_id'):
            missing(f'{side}_airport', f'No {label} airport')
    if flight.get('origin_airport_id') and flight.get('origin_airport_id') == flight.get('dest_airport_id'):
        problem('same_airport', 'Departure and arrival airport are the same')

    at = {}
    for key, side, label in TIMES:
        at[key] = flight_tracks.local_time(flight, key, side)
        # A timezone that cannot be read is reported on the airport instead.
        if not blank(flight.get(key)) and not flight_tracks.local_time({'date': date, key: flight[key]}, key, side):
            problem(f'{key}_unreadable', f'The {label} time cannot be read')
    if valid_date and at['std'] and re.match(r'\d{4}-\d\d-\d\d', str(flight['std'])) and str(flight['std'])[:10] != date:
        problem('date_mismatch', f"Flight date is {date} but it is scheduled to leave on {str(flight['std'])[:10]}")

    direct = flight_tracks.direct_km(flight)
    for start, end, kind, field in (('std', 'sta', 'scheduled', 'duration_scheduled'),
                                    ('atd', 'ata', 'actual', 'duration_actual')):
        options = flight_tracks.duration_options(flight, start, end)
        if options == []:
            problem(f'{kind}_order', f'The {kind} arrival is not within a day after the {kind} departure')
        elif options:
            if flight.get(field) is not None and flight[field] not in options:
                problem(f'{kind}_duration', f"The {kind} duration is {_span(flight[field])} but the times give {_span(options[0])}")
            if direct:
                speeds = [direct / (minutes / 60) for minutes in options]
                if min(speeds) > MAX_AVERAGE_KMH:
                    problem(f'{kind}_too_fast', f'The {kind} times leave only {_span(options[0])} for {round(direct):,} km')
                elif direct >= SHORT_FLIGHT_KM and max(speeds) < MIN_AVERAGE_KMH:
                    problem(f'{kind}_too_slow', f'The {kind} times give {_span(options[0])} for only {round(direct):,} km')
    for planned, actual, label in (('std', 'atd', 'departure'), ('sta', 'ata', 'arrival')):
        if at[planned] and at[actual]:
            late = (at[actual] - at[planned]).total_seconds() / 60
            if late > LATE_MINUTES or late < -EARLY_MINUTES:
                problem(f'{label}_shift', f"The actual {label} is {_span(abs(late))} {'after' if late > 0 else 'before'} schedule")
    for key in ('atd', 'ata'):
        if at[key] and at[key] > now + timedelta(minutes=5):
            problem(f'{key}_future', f"The actual {'departure' if key == 'atd' else 'arrival'} is in the future")

    stored = flight_tracks.number(flight.get('distance'))
    if stored and direct:
        if stored < direct * 0.95 - 5:
            problem('distance_short', f'The distance is {round(stored):,} km, shorter than the {round(direct):,} km between the airports')
        elif stored > direct * 1.5 + 100:
            problem('distance_long', f'The distance is {round(stored):,} km, far more than the {round(direct):,} km between the airports')

    if done:
        if not flight.get('aircraft_model_id'):
            missing('aircraft', 'No aircraft')
        if blank(flight.get('registration')):
            missing('registration', 'No registration')
        gone = [label for key, label in (('atd', 'departure'), ('ata', 'arrival')) if blank(flight.get(key))]
        if gone:
            missing('actual_times', f"No actual {' or '.join(gone)} time")
        if not stored:
            missing('distance', 'No distance')
        if blank(flight.get('seat_number')) and blank(flight.get('seat_type')):
            optional('seat', 'No seat')
        if blank(flight.get('flight_class')):
            optional('cabin', 'No cabin class')
        ends = [label for key, label in (('origin_terminal', 'departure'), ('dest_terminal', 'arrival'))
                if blank(flight.get(key)) and flight.get(key.replace('terminal', 'airport_id')) in several_terminals]
        if ends:
            optional('terminal', f"No {' or '.join(ends)} terminal")
    else:
        gone = [label for key, label in (('std', 'departure'), ('sta', 'arrival')) if blank(flight.get(key))]
        if gone:
            missing('scheduled_times', f"No scheduled {' or '.join(gone)} time")
    return found


def sequence_issues(flights):
    """Issues that only show when flights are compared: repeats, overlaps and unrecorded trips."""
    found = {}
    add = lambda flight, *args: found.setdefault(flight['id'], []).append(issue(*args))
    name = lambda flight: f"{flight.get('flight_number') or 'a flight'} on {flight.get('date') or 'an unknown date'}"

    seen = {}
    for flight in flights:
        number = re.sub(r'\s+', '', str(flight.get('flight_number') or '')).upper()
        # The same number can be flown twice in a day only as two different legs.
        key = (number, flight.get('date'), flight.get('origin_airport_id'), flight.get('dest_airport_id'))
        if number and flight.get('date'):
            if key in seen:
                add(flight, 'problem', 'duplicate', 'Recorded twice with the same number, date and route')
                add(seen[key], 'problem', 'duplicate', 'Recorded twice with the same number, date and route')
                continue
            seen[key] = flight

    timed = []
    for flight in seen.values():
        leaves, lands = (flight_tracks.departure(flight), flight_tracks.completion(flight))
        has_times = not (blank(flight.get('std')) and blank(flight.get('atd'))) and \
            not (blank(flight.get('sta')) and blank(flight.get('ata')))
        if has_times and leaves and lands and leaves < lands:
            timed.append((leaves, lands, flight))
    timed.sort(key=lambda row: (row[0], row[2]['id']))
    for (_, lands, before), (leaves, _, flight) in zip(timed, timed[1:]):
        if leaves < lands:
            add(flight, 'problem', 'overlap', f'Leaves before {name(before)} has landed')
            continue
        end, start = flight_tracks.airport(before, 'dest'), flight_tracks.airport(flight, 'origin')
        if end and start:
            km = flight_tracks.distance_km({'lat': end[0], 'lon': end[1]}, start)
            if km > UNRECORDED_TRIP_KM:
                add(flight, 'optional', 'unrecorded_trip',
                    f"Starts {round(km):,} km from where {name(before)} ended ({before.get('dest_code') or '?'} to "
                    f"{flight.get('origin_code') or '?'}). A flight may be missing here")
    return found


def job_issue(job, flight, now):
    """An automatic update that needs a person. Failures that no longer matter are left out."""
    before = job['job_type'] == 'preflight_fill'
    if before and flight_tracks.completed(flight, now):
        return None
    if not before and not blank(flight.get('atd')) and not blank(flight.get('ata')):
        return None
    when = 'before departure' if before else 'after arrival'
    if job['status'] in ('failed', 'manual_required'):
        return issue('problem', 'update_failed', f'The automatic update {when} did not succeed. Refresh the flight or fill it in')
    if job['status'] == 'running' and (job.get('idle_minutes') or 0) >= STUCK_MINUTES:
        return issue('problem', 'update_stuck', f'The automatic update {when} was interrupted. Refresh the flight or fill it in')
    return None


def check_flights(flights, jobs, now, several_terminals=()):
    """Issues of every flight that has some, by flight id."""
    between = sequence_issues(flights)
    by_id = {flight['id']: flight for flight in flights}
    for job in jobs or []:
        flight = by_id.get(job['flight_id'])
        found = flight and job_issue(job, flight, now)
        if found:
            between.setdefault(flight['id'], []).append(found)
    result = {}
    for flight in flights:
        issues = flight_issues(flight, now, several_terminals) + between.get(flight['id'], [])
        if issues:
            result[flight['id']] = ordered(issues)
    return result


def _repeated(rows, key):
    groups = {}
    for row in rows:
        value = key(row)
        if value:
            groups.setdefault(value, []).append(row['id'])
    return {row_id for ids in groups.values() if len(ids) > 1 for row_id in ids}


def _code(row, field):
    return str(row.get(field) or '').strip().upper()


def _zone(name):
    try:
        return ZoneInfo(str(name).strip())
    except (ZoneInfoNotFoundError, ValueError, OSError):
        return None


def _offset_hours(zone, now):
    # Standard time: daylight saving must not decide whether a longitude fits.
    moments = [datetime(now.year, month, 1, tzinfo=timezone.utc) for month in (1, 7)]
    return min(moment.astimezone(zone).utcoffset().total_seconds() / 3600 for moment in moments)


def check_airports(airports, cities, now):
    result = {}
    towns = {city['id']: city for city in cities}
    twins = _repeated(airports, lambda row: _code(row, 'iata_code')) | _repeated(airports, lambda row: _code(row, 'icao_code'))
    for row in airports:
        found = []
        for field, label, size in (('iata_code', 'IATA', 3), ('icao_code', 'ICAO', 4)):
            code = _code(row, field)
            if not code:
                found.append(issue('missing', field, f'No {label} code'))
            elif not re.fullmatch(rf'[A-Z0-9]{{{size}}}', code):
                found.append(issue('problem', f'{field}_format', f'{label} code “{code}” should have {size} letters'))
        if row['id'] in twins:
            found.append(issue('problem', 'duplicate', 'Another airport has the same code'))
        place = None
        if blank(row.get('lat')) or blank(row.get('lon')):
            found.append(issue('missing', 'coordinates', 'No coordinates'))
        else:
            place = flight_tracks.coordinates(row['lat'], row['lon'])
            if not place or place == (0, 0):
                found.append(issue('problem', 'coordinates_invalid', 'The coordinates are not a real position'))
                place = None
        city = towns.get(row.get('city_id'))
        if not city:
            found.append(issue('missing', 'city', 'No city'))
        if blank(row.get('timezone')):
            found.append(issue('missing', 'timezone', 'No timezone'))
        else:
            zone = _zone(row['timezone'])
            if not zone:
                found.append(issue('problem', 'timezone_invalid', f"Timezone “{row['timezone']}” is not recognised"))
            else:
                # Solar time and clock time differ by hours at most; more means a swapped sign or wrong zone.
                gap = abs(_offset_hours(zone, now) - place[1] / 15) if place else 0
                if min(gap, 24 - gap) > TIMEZONE_HOURS:
                    found.append(issue('problem', 'timezone_position', 'The timezone does not fit the coordinates'))
                other = _zone(city['timezone']) if city and not blank(city.get('timezone')) else None
                if other and _offset_hours(other, now) != _offset_hours(zone, now):
                    found.append(issue('problem', 'timezone_city', f"The timezone differs from {city['name']}, its city"))
        if found:
            result[row['id']] = ordered(found)
    return result


def check_cities(cities):
    result = {}
    twins = _repeated(cities, lambda row: (str(row.get('name') or '').strip().casefold(), _code(row, 'country_code') or _code(row, 'country')))
    for row in cities:
        found = [issue('missing', field, text) for field, text in
                 (('country', 'No country'), ('country_code', 'No country code'),
                  ('continent', 'No continent'), ('timezone', 'No timezone')) if blank(row.get(field))]
        code = _code(row, 'country_code')
        if code and not re.fullmatch('[A-Z]{2}', code):
            found.append(issue('problem', 'country_code_format', f'Country code “{code}” should have 2 letters'))
        if not blank(row.get('timezone')) and not _zone(row['timezone']):
            found.append(issue('problem', 'timezone_invalid', f"Timezone “{row['timezone']}” is not recognised"))
        if row['id'] in twins:
            found.append(issue('problem', 'duplicate', 'Another city has the same name and country'))
        if found:
            result[row['id']] = ordered(found)
    return result


def check_airlines(airlines):
    result = {}
    # Two airlines may share an IATA code, but an ICAO code belongs to one.
    twins = _repeated(airlines, lambda row: _code(row, 'icao_code'))
    for row in airlines:
        found = []
        for field, label, size in (('iata_code', 'IATA', 2), ('icao_code', 'ICAO', 3)):
            code = _code(row, field)
            if not code:
                found.append(issue('missing', field, f'No {label} code'))
            elif not re.fullmatch(rf'[A-Z0-9]{{{size}}}', code):
                found.append(issue('problem', f'{field}_format', f'{label} code “{code}” should have {size} characters'))
        if row['id'] in twins:
            found.append(issue('problem', 'duplicate', 'Another airline has the same ICAO code'))
        if blank(row.get('logo_url')) and blank(row.get('logo_source_url')):
            found.append(issue('optional', 'logo', 'No logo'))
        if blank(row.get('country')):
            found.append(issue('optional', 'country', 'No country'))
        if blank(row.get('website_url')):
            found.append(issue('optional', 'website', 'No website'))
        if found:
            result[row['id']] = ordered(found)
    return result


def check_aircraft(models):
    result = {}
    twins = _repeated(models, lambda row: tuple(str(row.get(field) or '').strip().casefold()
                                                for field in ('manufacturer', 'model', 'series', 'subtype', 'name')))
    for row in models:
        found = [issue('missing', field, text) for field, text in
                 (('manufacturer', 'No manufacturer'), ('model', 'No model')) if blank(row.get(field))]
        if row['id'] in twins:
            found.append(issue('problem', 'duplicate', 'The same aircraft is listed twice'))
        if found:
            result[row['id']] = ordered(found)
    return result


def report(flights, jobs, airports, airlines, cities, models, now):
    """Every record with issues, most serious first, plus what was checked."""
    route = lambda row: f"{row.get('origin_code') or '?'} → {row.get('dest_code') or '?'}"
    codes = lambda row: ' · '.join(filter(None, (_code(row, 'iata_code'), _code(row, 'icao_code'))))
    aircraft = lambda row: ' '.join(str(row[field]) for field in ('manufacturer', 'name') if row.get(field))
    several = {row['id'] for row in airports if len(list(filter(str.strip, str(row.get('terminals') or '').split(',')))) > 1}
    kinds = [
        ('flights', flights, check_flights(flights, jobs, now, several),
         lambda row: row.get('flight_number') or 'Unnamed flight', lambda row: f"{row.get('date') or 'No date'} · {route(row)}"),
        ('airports', airports, check_airports(airports, cities, now), lambda row: row['name'], codes),
        ('cities', cities, check_cities(cities), lambda row: row['name'], lambda row: row.get('country') or ''),
        ('airlines', airlines, check_airlines(airlines), lambda row: row['name'], codes),
        ('aircraft_models', models, check_aircraft(models),
         lambda row: aircraft(row) or 'Unnamed aircraft', lambda row: ' '.join(str(row[f]) for f in ('model', 'series') if row.get(f))),
    ]
    records = [dict(type=kind, id=row['id'], title=title(row), detail=detail(row), issues=found[row['id']])
               for kind, rows, found, title, detail in kinds for row in rows if row['id'] in found]
    return dict(checked={kind: len(rows) for kind, rows, *_ in kinds}, records=records,
                checked_at=now.isoformat())
