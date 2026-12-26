"""Flight track validation and playback data. Stored AeroAPI units stay unchanged."""

import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

GAP_SECONDS = 300
# No airliner covers ground this fast, even with a strong jet stream behind it.
MAX_GROUND_KMH = 1300
# A stored distance this close to the great circle carries no routing information.
DIRECT_TOLERANCE = 0.015
UTC = timezone.utc


def number(value):
    try:
        n = float(value)
        return n if math.isfinite(n) else None
    except (TypeError, ValueError, OverflowError):
        return None


def coordinates(lat, lon):
    lat, lon = number(lat), number(lon)
    if lat is not None and lon is not None and abs(lat) <= 90 and abs(lon) <= 180:
        return lat, lon


def airport(flight, side):
    return coordinates(flight.get(side + '_lat'), flight.get(side + '_lon'))


def identity(flight):
    return [str(flight.get(field) or '') for field in
            ('flight_number', 'date', 'origin_airport_id', 'dest_airport_id')]


def local_time(flight, key, side, fold=0):
    value = str(flight.get(key) or '')
    if not value:
        return None
    if ':' in value and '-' not in value[:5]:
        value = f"{flight['date']} {value}"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(flight.get(side + '_timezone') or 'UTC'), fold=fold)
        return dt.astimezone(UTC)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def arrival(flight):
    return local_time(flight, 'ata', 'dest') or local_time(flight, 'sta', 'dest')


def departure(flight):
    """When the flight left or should leave, for ordering. A bare date counts from its first minute."""
    return next(filter(None, (local_time(flight, key, 'origin') for key in
                              ('atd', 'dep_time_actual', 'std', 'dep_time_scheduled', 'date'))), None)


def completion(flight):
    """The moment the flight counts as completed.

    A recorded arrival is final. Until there is one, a late departure moves the
    expected arrival by the same delay, but an early one never brings it forward.
    """
    def first(side, *keys):
        return next(filter(None, (local_time(flight, key, side) for key in keys)), None)

    landed = first('dest', 'ata', 'arr_time_actual')
    if landed:
        return landed
    due = first('dest', 'sta', 'arr_time_scheduled')
    scheduled = first('origin', 'std', 'dep_time_scheduled')
    left = first('origin', 'atd', 'dep_time_actual')
    if due and scheduled and due <= scheduled:
        due = None  # Contradictory schedule: the arrival cannot be trusted.
    if due and scheduled and left:
        return max(due, left + (due - scheduled))
    start = left or scheduled
    if due and not (start and due <= start):
        return due
    # Without a usable arrival, wait for the day to end and for the flight to be flown.
    day = local_time(flight, 'date', 'dest')
    day = day and day + timedelta(days=1)
    flown = start and start + timedelta(hours=1 + (direct_km(flight) or 0) / 800)
    return max(filter(None, (day, flown)), default=None)


def completed(flight, now):
    end = completion(flight)
    return bool(end and end <= now)


def timing(flight):
    """Instants the pages use for status and order, so they need no timezone rules of their own."""
    return {name: value.isoformat() if value else None for name, value in
            (('completes_utc', completion(flight)), ('sort_utc', departure(flight)))}


def newest_first(flights):
    flights.sort(key=lambda flight: (flight['sort_utc'] or '', flight['id']), reverse=True)
    return flights


def distance_km(point, airport_coords):
    lat, lon = map(math.radians, airport_coords)
    phi, lam = math.radians(point['lat']), math.radians(point['lon'])
    a = math.sin((lat-phi)/2)**2 + math.cos(lat)*math.cos(phi)*math.sin((lon-lam)/2)**2
    return 12742 * math.asin(math.sqrt(min(1, a)))


DURATION_FIELDS = {'duration_scheduled': ('std', 'sta'), 'duration_actual': ('atd', 'ata')}


def minutes_between(start, end):
    """Whole minutes between two instants, matching the HH:MM times shown; None if implausible."""
    if not start or not end:
        return None
    gap = end.replace(second=0, microsecond=0) - start.replace(second=0, microsecond=0)
    return int(gap.total_seconds() // 60) if timedelta(0) < gap < timedelta(days=1) else None


def duration_options(flight, departure, arrival):
    """Possible durations of a local departure/arrival pair, most likely first.

    None means it cannot be calculated (a time or timezone is missing). An empty list
    means the times contradict each other. Several values only occur when a local time
    happens twice because clocks go back.
    """
    if not flight.get('origin_timezone') or not flight.get('dest_timezone'):
        return None
    starts = [local_time(flight, departure, 'origin', fold) for fold in (0, 1)]
    ends = [local_time(flight, arrival, 'dest', fold) for fold in (0, 1)]
    if not starts[0] or not ends[0]:
        return None
    options = [minutes_between(start, end) for start in starts for end in ends]
    return list(dict.fromkeys(value for value in options if value))


def duration_updates(flight):
    """Stored durations that disagree with the flight's own times, with the right values."""
    updates = {}
    for field, (departure, arrival) in DURATION_FIELDS.items():
        options = duration_options(flight, departure, arrival)
        if options is None or flight.get(field) in options:
            continue
        value = options[0] if options else None
        if value != flight.get(field):
            updates[field] = value
    return updates


def planned_figures(flight):
    """Scheduled minutes and great-circle km for values the record does not have yet.

    Derived on every read, so an estimate can never block the recorded distance
    that arrives after landing.
    """
    minutes = None
    if not flight.get('duration_scheduled'):
        minutes = next(iter(duration_options(flight, 'std', 'sta') or []), None)
    direct = direct_km(flight)
    estimate = round(direct) or None if direct is not None and not flight.get('distance') else None
    return dict(duration_planned=minutes, distance_estimated=estimate,
                distance_source=distance_source(flight, direct))


def direct_km(flight):
    origin, dest = airport(flight, 'origin'), airport(flight, 'dest')
    return distance_km(dict(lat=origin[0], lon=origin[1]), dest) if origin and dest else None


def distance_source(flight, direct):
    """What the flight's distance describes. None of these is the path actually flown.

    estimated: nothing stored, great circle shown instead. direct: the stored value is the
    great circle. route: a longer (or, if mistyped, shorter) stored route distance.
    """
    stored = number(flight.get('distance'))
    if not stored:
        return 'estimated' if direct else None
    if not direct:
        return 'route'
    return 'direct' if abs(stored - direct) <= max(5, direct * DIRECT_TOLERANCE) else 'route'


def parse_time(value):
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is not None:
            return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def impossible_hop(a, b):
    """True when two fixes are too far apart for the time between them."""
    km = distance_km(a[1], (b[1]['lat'], b[1]['lon']))
    hours = abs((b[0] - a[0]).total_seconds()) / 3600
    # Short hops are ignored: rounding of timestamps alone can look like a high speed.
    return km > 10 and km > MAX_GROUND_KMH * hours


def without_spikes(fixes):
    """Drop single stray fixes: impossible to reach and to leave, while their neighbours agree."""
    kept = []
    for i, fix in enumerate(fixes):
        following = fixes[i+1] if i + 1 < len(fixes) else None
        if (kept and following and impossible_hop(kept[-1], fix) and impossible_hop(fix, following)
                and not impossible_hop(kept[-1], following)):
            continue
        kept.append(fix)
    return kept


def without_speed_glitches(points):
    """Blank single speed readings that leap away from two neighbours that agree."""
    speeds = [point['speed_kmh'] for point in points]
    cleaned = [dict(point) for point in points]
    for i in range(1, len(points) - 1):
        before, speed, after = speeds[i-1:i+2]
        if None not in (before, speed, after) and abs(before - after) < 100 \
                and min(abs(speed - before), abs(speed - after)) > 200:
            cleaned[i]['speed_kmh'] = None
    return cleaned


def track_metrics(flight, times, points, gaps):
    """Measure sampled intervals only. Gate and taxi times aren't ground track fixes."""
    duration = (times[-1] - times[0]).total_seconds()
    missing = {gap['index'] for gap in gaps}
    covered = duration - sum(gap['seconds'] for gap in gaps)
    hops = [distance_km(points[i-1], (points[i]['lat'], points[i]['lon'])) for i in range(1, len(points))]
    sampled = sum(km for i, km in enumerate(hops, 1) if i not in missing)
    # The shortest path the aircraft can have taken where no positions were received.
    bridged = sum(km for i, km in enumerate(hops, 1) if i in missing)
    for point, side in [(points[0], 'origin'), (points[-1], 'dest')]:
        coords = airport(flight, side)
        end = distance_km(point, coords) if coords else 0
        bridged += end if end > 25 else 0
    unreliable = not covered or any(gap.get('jump') for gap in gaps)
    direct = direct_km(flight)
    return dict(duration_seconds=duration, covered_seconds=covered,
                coverage_percent=round(100 * covered / duration, 1),
                sampled_km=round(sampled, 1) if covered else None,
                bridged_km=round(bridged, 1),
                track_km=None if unreliable else round(sampled + bridged, 1),
                direct_km=round(direct, 1) if direct is not None else None)


def recording(raw, flight):
    """Validate both legacy arrays and new recordings, dropping projected fixes."""
    if not isinstance(raw, list):
        return None
    samples = {}
    for p in raw:
        if not isinstance(p, dict) or p.get('update_type') == 'TP':
            continue
        coord = coordinates(p.get('lat'), p.get('lon'))
        dt = parse_time(p.get('timestamp'))
        if not coord or not dt:
            continue
        # AeroAPI altitude is in hundreds of feet and groundspeed in knots.
        alt, spd = number(p.get('alt')), number(p.get('spd'))
        samples[dt] = dict(lat=coord[0], lon=coord[1], timestamp=dt.isoformat(),
                           altitude_m=round(alt * 30.48) if alt is not None else None,
                           speed_kmh=round(spd * 1.852) if spd is not None else None)
    if len(samples) < 3:
        return None
    fixes = without_spikes(sorted(samples.items()))
    if len(fixes) < 3:
        return None
    times = [t for t, _ in fixes]
    points = without_speed_glitches([point for _, point in fixes])
    start = local_time(flight, 'atd', 'origin') or local_time(flight, 'std', 'origin')
    day = local_time(flight, 'date', 'origin')
    if not day or not day - timedelta(hours=3) <= times[0] <= day + timedelta(hours=30):
        return None
    if start and abs(times[0] - start) > timedelta(hours=6):
        return None
    partial = False
    for point, side in [(points[0], 'origin'), (points[-1], 'dest')]:
        coords = airport(flight, side)
        if coords:
            distance = distance_km(point, coords)
            if distance > 100:
                return None
            partial |= distance > 25
    gaps = []
    for i in range(1, len(times)):
        seconds = (times[i] - times[i-1]).total_seconds()
        if seconds > GAP_SECONDS:
            gaps.append({'index': i, 'seconds': seconds})
        elif impossible_hop(fixes[i-1], fixes[i]):
            gaps.append({'index': i, 'seconds': seconds, 'jump': True})
    end = arrival(flight)
    if end and abs(end - times[-1]) > timedelta(minutes=45):
        partial = True
    if start and abs(start - times[0]) > timedelta(minutes=45):
        partial = True
    return dict(source='aeroapi', status='partial' if gaps or partial else 'recorded',
                points=points, gaps=gaps, rejected=len(samples) - len(points), metrics=track_metrics(flight, times, points, gaps))


def cached(flight):
    try:
        value = json.loads(flight.get('track_data') or 'null')
    except (ValueError, TypeError):
        return None
    if isinstance(value, list):
        # Only timestamped legacy points can pass validation. Old synthetic
        # arrays never contained timestamps and cannot block later collection.
        if not airport(flight, 'origin') or not airport(flight, 'dest'):
            return None
        return recording(value, flight)
    if isinstance(value, dict) and value.get('identity') == identity(flight) and value.get('version') == 1:
        track = recording(value.get('points'), flight)
        if track:
            track['fetched_at'] = value.get('fetched_at')
        return track


def can_replace(previous, track):
    """Never replace a longer recording with a shortened or more fragmented one."""
    if previous['status'] == 'recorded' and track['status'] != 'recorded':
        return False

    return track['metrics']['covered_seconds'] >= previous['metrics']['covered_seconds']
