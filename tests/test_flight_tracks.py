import json
from datetime import datetime, timezone
import os
import unittest
from unittest.mock import MagicMock, patch

from flask import g
from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

import app
import flight_tracks


class FlightTrackTests(unittest.TestCase):
    def setUp(self):
        self.flight = dict(id=5, date='2024-05-02', flight_number='TEST1',
                           origin_airport_id=10, dest_airport_id=11,
                           origin_code='AAA', dest_code='BBB', origin_icao='AAAA', dest_icao='BBBB',
                           origin_timezone='Asia/Tokyo', dest_timezone='Asia/Tokyo',
                           atd='2024-05-02 00:10', ata='2024-05-02 00:20',
                           origin_lat=35, origin_lon=140, dest_lat=36, dest_lon=141, track_data=None)
        self.raw = [dict(lat=35+i/2, lon=140+i/2, alt=370, spd=484,
                         timestamp=f'2024-05-01T15:{10+5*i}:00Z') for i in range(3)]
        self.match = dict(fa_flight_id='FA-1', scheduled_out='2024-05-01T15:10:00Z',
                          actual_on='2024-05-01T15:20:00Z',
                          origin={'code':'AAAA'}, destination={'code':'BBBB'})
        self.conn = MagicMock()
        self.conn.execute.return_value.rowcount = 1
        for name, value in [('query_db', self.flight), ('database.get_db', self.conn),
                            ('fetch_aeroapi_data', [self.match]), ('_fetch_track_positions', self.raw)]:
            mock = patch('app.' + name, return_value=value)
            setattr(self, name.split('.')[-1], mock.start())
            self.addCleanup(mock.stop)

    def request(self, method='GET', key='configured', now=None):
        with app.app.test_request_context('/api/flights/5/track', method=method), patch.object(app, 'datetime', wraps=datetime) as clock:
            clock.now.return_value = now or datetime(2024, 5, 3, tzinfo=timezone.utc)
            g.user = {'id': 23, 'api_key_encrypted': key}
            return app.app.make_response(app.get_flight_track(id=5))

    def test_missing_record_is_scoped_and_returns_404(self):
        self.query_db.return_value = None
        self.assertEqual(self.request().status_code, 404)
        self.assertEqual(self.query_db.call_args.args[1], (23, 23, 5, 23))

    def test_legacy_simulation_is_never_recorded_or_saved(self):
        self.flight['track_data'] = json.dumps([dict(lat=1, lon=1, alt=35000, spd=870)] * 35)
        for key in (None, 'configured'):
            data = self.request(key=key).get_json()
            self.assertEqual(data['status'], 'estimated')
            self.assertTrue(all(set(p) == {'lat', 'lon'} for p in data['points']))
        self.fetch_aeroapi_data.assert_not_called()
        self.conn.execute.assert_not_called()

    def test_future_or_missing_airports(self):
        self.flight.update(ata=None, date='2099-01-01')
        self.assertEqual(self.request('POST').get_json()['status'], 'upcoming')
        self.fetch_aeroapi_data.assert_not_called()
        self.flight.update(dest_lon=None)
        self.assertEqual(self.request().get_json()['status'], 'unavailable')

    def test_legacy_units_time_order_and_deduplication(self):
        self.raw[0].update(alt=None, spd=0)
        self.flight['track_data'] = json.dumps(self.raw[::-1] + [self.raw[1], {}, dict(self.raw[2], lat=91)])
        data = self.request(key=None).get_json()
        self.assertEqual(data['status'], 'recorded')
        self.assertEqual(len(data['points']), 3)
        self.assertIsNone(data['points'][0]['altitude_m'])
        self.assertEqual(data['points'][0]['speed_kmh'], 0)
        self.assertEqual(data['points'][1]['altitude_m'], 11278)
        self.assertEqual(data['points'][1]['speed_kmh'], 896)

    def test_missing_intervals_and_projection(self):
        self.raw[-1]['timestamp'] = '2024-05-01T17:15:00Z'
        self.flight['track_data'] = json.dumps(self.raw + [dict(self.raw[1], timestamp='2024-05-01T16:00:00Z', update_type='TP')])
        data = self.request().get_json()
        self.assertEqual(data['status'], 'partial')
        self.assertEqual(data['gaps'], [{'index': 2, 'seconds': 7200}])

    def test_coverage_and_distance_skip_missing_intervals(self):
        self.raw[2]['timestamp'] = '2024-05-01T15:30:00Z'
        metrics = flight_tracks.recording(self.raw, self.flight)['metrics']
        self.assertEqual(metrics['duration_seconds'], 1200)
        self.assertEqual(metrics['covered_seconds'], 300)
        self.assertEqual(metrics['coverage_percent'], 25)
        self.assertAlmostEqual(metrics['sampled_km'], 71.8, delta=0.4)
        self.assertAlmostEqual(metrics['direct_km'], 143.4, delta=0.4)

    def test_gaps_are_bridged_separately_from_measured_distance(self):
        self.raw[2]['timestamp'] = '2024-05-01T15:30:00Z'
        metrics = flight_tracks.recording(self.raw, self.flight)['metrics']
        self.assertAlmostEqual(metrics['bridged_km'], 71.6, delta=0.4)
        self.assertAlmostEqual(metrics['track_km'], metrics['sampled_km'] + metrics['bridged_km'], delta=0.2)

    def test_missing_departure_is_bridged_from_the_airport(self):
        track = flight_tracks.recording(self.raw, dict(self.flight, origin_lat=34.5))
        self.assertEqual(track['status'], 'partial')
        self.assertAlmostEqual(track['metrics']['bridged_km'], 55.6, delta=0.4)

    def test_stray_position_is_ignored(self):
        stray = dict(self.raw[0], lat=45, timestamp='2024-05-01T15:12:00Z')
        clean, track = (flight_tracks.recording(raw, self.flight) for raw in (self.raw, self.raw + [stray]))
        self.assertEqual((track['status'], track['rejected'], track['metrics']), ('recorded', 1, clean['metrics']))

    def test_single_speed_glitch_is_blanked_but_real_changes_stay(self):
        for spd, expected in ((700, None), (520, 963)):
            with self.subTest(spd=spd):
                track = flight_tracks.recording([self.raw[0], dict(self.raw[1], spd=spd), self.raw[2]], self.flight)
                self.assertEqual(track['points'][1]['speed_kmh'], expected)
                self.assertEqual(track['points'][0]['speed_kmh'], 896)

    def test_unexplained_jump_gives_no_flown_distance(self):
        moved = [dict(p, lat=p['lat'] + 6) for p in self.raw]
        for i, point in enumerate(moved):
            point['timestamp'] = f'2024-05-01T15:1{1+i}:00Z'
        track = flight_tracks.recording(self.raw + moved, self.flight)
        self.assertEqual(track['status'], 'partial')
        self.assertTrue(any(gap.get('jump') for gap in track['gaps']))
        self.assertIsNone(track['metrics']['track_km'])

    def test_distance_source_never_claims_a_flown_path(self):
        direct = flight_tracks.direct_km(self.flight)
        for stored, expected in [(None, 'estimated'), (0, 'estimated'), (round(direct), 'direct'),
                                 (round(direct * 1.01), 'direct'), (round(direct * 1.2), 'route'), (round(direct * .8), 'route')]:
            with self.subTest(stored=stored):
                self.assertEqual(flight_tracks.planned_figures(dict(self.flight, distance=stored))['distance_source'], expected)
        self.assertIsNone(flight_tracks.planned_figures(dict(self.flight, dest_lat=None))['distance_source'])
        self.assertEqual(flight_tracks.planned_figures(dict(self.flight, dest_lat=None, distance=900))['distance_source'], 'route')

    def test_entirely_missing_intervals_are_not_zero_distance(self):
        self.raw[1]['timestamp'] = '2024-05-01T15:25:00Z'
        self.raw[2]['timestamp'] = '2024-05-01T15:40:00Z'
        metrics = flight_tracks.recording(self.raw, self.flight)['metrics']
        self.assertEqual(metrics['coverage_percent'], 0)
        self.assertIsNone(metrics['sampled_km'])

    def test_continuous_recording_uses_first_and_last_fix(self):
        self.flight['atd'] = '2024-05-02 00:01'
        metrics = flight_tracks.recording(self.raw, self.flight)['metrics']
        self.assertEqual(metrics['coverage_percent'], 100)
        self.assertEqual(metrics['covered_seconds'], 600)
        self.assertAlmostEqual(metrics['sampled_km'], metrics['direct_km'], delta=0.2)

    def test_stale_or_malformed_legacy_recordings(self):
        for change in [dict(date='2024-05-05'), dict(dest_lat=30)]:
            self.assertIsNone(flight_tracks.cached(dict(self.flight, track_data=json.dumps(self.raw), **change)))
        for value in ('broken', '{}', '[null, 3, 4]'):
            self.assertIsNone(flight_tracks.cached(dict(self.flight, track_data=value)))

    def test_history_does_not_spend_quota_or_replace_cache(self):
        self.flight['track_data'] = json.dumps(self.raw)
        for method in ('GET', 'POST'):
            data = self.request(method, now=datetime(2024, 5, 21, tzinfo=timezone.utc)).get_json()
            self.assertFalse(data['can_refresh'])
            self.assertEqual(data['refresh_reason'], 'history_required')
            self.assertEqual(len(data['points']), 3)
        self.fetch_aeroapi_data.assert_not_called()
        self.conn.execute.assert_not_called()

    def test_recent_departure_on_cutoff_day(self):
        now = datetime(2024, 5, 11, 15, 5, tzinfo=timezone.utc)
        self.assertTrue(self.request('POST', now=now).get_json()['refreshed'])
        self.assertEqual(self.fetch_aeroapi_data.call_args.args[1], '2024-05-01T15:05:10Z')

    def test_refresh_looks_up_the_airline_icao_number(self):
        self.flight.update(airline_id=7, flight_number='AB12')
        self.conn.execute.return_value.fetchone.return_value = ('AB', 'ABC')
        self.request('POST')
        self.assertEqual(self.fetch_aeroapi_data.call_args.args[0], 'ABC12')

    def test_refresh_reason_is_safe(self):
        for error, reason in [(ValueError('API Status 429'), 'rate_limit'),
                              (ValueError('API Status 403'), 'access'),
                              (app.requests.Timeout('private'), 'timeout'),
                              (ValueError('private'), 'lookup_failed')]:
            self.fetch_aeroapi_data.side_effect = error
            data = self.request('POST').get_json()
            self.assertEqual(data['refresh_reason'], reason)
            self.assertNotIn('private', str(data))

    def test_refresh_requires_unique_local_day_and_route(self):
        for candidates in ([dict(self.match, destination={'code':'OTHER'})], [self.match, self.match],
                           [dict(self.match, scheduled_out='2024-05-02T22:00:00Z')],
                           [dict(self.match, actual_on=None)]):
            self.fetch_aeroapi_data.return_value = candidates
            self.assertFalse(self.request('POST').get_json()['refreshed'])
        self._fetch_track_positions.assert_not_called()

    def test_refresh_stores_raw_units_and_binds_identity(self):
        data = self.request('POST').get_json()
        self.assertTrue(data['refreshed'])
        self._fetch_track_positions.assert_called_once_with('FA-1')
        sql, args = self.conn.execute.call_args.args
        self.assertIn('user_id = ?', sql)
        self.assertEqual(args[1:3], (5, 23))
        self.flight['track_data'] = args[0]
        self.assertEqual(self.request().get_json()['points'], data['points'])
        for key in ['flight_number', 'origin_airport_id', 'dest_airport_id', 'date']:
            self.assertIsNone(flight_tracks.cached(dict(self.flight, **{key:'changed'})))

    def test_refresh_failure_does_not_replace_existing_recording(self):
        self.flight['track_data'] = json.dumps(self.raw)
        for replacement in ([], self.raw[:2], [*self.raw[:2],dict(self.raw[-1],timestamp='2024-05-01T16:00:00Z')]):
            self._fetch_track_positions.return_value = replacement
            self.assertEqual(self.request('POST').get_json()['status'], 'recorded')
        self.conn.execute.assert_not_called()

    def test_arrival_reuses_existing_match_and_skips_existing_recording(self):
        app._archive_arrival_track(23, 5, self.match)
        self.flight['track_data'] = self.conn.execute.call_args.args[1][0]
        app._archive_arrival_track(23, 5, self.match)
        self._fetch_track_positions.assert_called_once_with('FA-1')
        self.fetch_aeroapi_data.assert_not_called()

    def test_concurrent_change_is_not_reported_as_saved(self):
        self.conn.execute.return_value.rowcount = 0
        self.assertFalse(self.request('POST').get_json()['refreshed'])

    def test_failed_provider_keeps_previous_and_reports_failure(self):
        self.flight['track_data'] = json.dumps(self.raw)
        self._fetch_track_positions.side_effect = TimeoutError()
        data = self.request('POST').get_json()
        self.assertEqual(data['status'], 'recorded')
        self.assertTrue(data['lookup_failed'])
        self.conn.execute.assert_not_called()


if __name__ == '__main__':
    unittest.main()
