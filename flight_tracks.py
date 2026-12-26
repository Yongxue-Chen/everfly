"""Flight track validation and playback data. Stored AeroAPI units stay unchanged."""

import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

GAP_SECONDS = 300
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


def local_time(flight, key, side):
    value = str(flight.get(key) or '')
    if not value:
        return None
    if ':' in value and '-' not in value[:5]:
        value = f"{flight['date']} {value}"
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=ZoneInfo(flight.get(side + '_timezone') or 'UTC'))
        return dt.astimezone(UTC)
    except (ValueError, ZoneInfoNotFoundError):
        return None


def arrival(flight):
    return local_time(flight, 'ata', 'dest') or local_time(flight, 'sta', 'dest')


def completed(flight, now):
    end = arrival(flight)
    if end:
        return end <= now
    day = local_time(flight, 'date', 'dest')
    return bool(day and day + timedelta(days=1) <= now)


def distance_km(point, airport_coords):
    lat, lon = map(math.radians, airport_coords)
    phi, lam = math.radians(point['lat']), math.radians(point['lon'])
    a = math.sin((lat-phi)/2)**2 + math.cos(lat)*math.cos(phi)*math.sin((lon-lam)/2)**2
    return 12742 * math.asin(math.sqrt(min(1, a)))


def planned_figures(flight):
    """Scheduled minutes and great-circle km for values the record does not have yet.

    Derived on every read and never stored, so they follow schedule changes and
    cannot block the recorded values that arrive after landing.
    """
    minutes = km = None
    if not flight.get('duration_scheduled') and flight.get('origin_timezone') and flight.get('dest_timezone'):
        start = local_time(flight, 'std', 'origin')
        end = local_time(flight, 'sta', 'dest')
        if start and end and timedelta(0) < end - start < timedelta(days=1):
            minutes = round((end - start).total_seconds() / 60)
    if not flight.get('distance'):
        origin, dest = airport(flight, 'origin'), airport(flight, 'dest')
        if origin and dest:
            km = round(distance_km(dict(lat=origin[0], lon=origin[1]), dest)) or None
    return dict(duration_planned=minutes, distance_estimated=km)


def parse_time(value):
    try:
        dt = datetime.fromisoformat(str(value))
        if dt.tzinfo is not None:
            return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        pass
    return None


def track_metrics(flight, times, points, gaps):
    """Measure sampled intervals only. Gate and taxi times aren't ground track fixes."""
    duration = (times[-1] - times[0]).total_seconds()
    missing = {gap['index'] for gap in gaps}
    covered = duration - sum(gap['seconds'] for gap in gaps)
    sampled = sum(distance_km(points[i-1], (points[i]['lat'], points[i]['lon']))
                  for i in range(1, len(points)) if i not in missing)
    origin, dest = airport(flight, 'origin'), airport(flight, 'dest')
    direct = distance_km(dict(lat=origin[0], lon=origin[1]), dest) if origin and dest else None
    return dict(duration_seconds=duration, covered_seconds=covered,
                coverage_percent=round(100 * covered / duration, 1),
                sampled_km=round(sampled, 1) if covered else None,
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
    times = sorted(samples)
    points = [samples[t] for t in times]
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
    end = arrival(flight)
    if end and abs(end - times[-1]) > timedelta(minutes=45):
        partial = True
    if start and abs(start - times[0]) > timedelta(minutes=45):
        partial = True
    return dict(source='aeroapi', status='partial' if gaps or partial else 'recorded',
                points=points, gaps=gaps, metrics=track_metrics(flight, times, points, gaps))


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
