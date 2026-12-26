import os
import unittest
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

import app
import flight_tracks


def utc(text):
    return datetime.fromisoformat(text).replace(tzinfo=timezone.utc)


class CompletionTest(unittest.TestCase):
    # Beijing 02:15 to Milan 06:30, 18:15Z to 05:30Z.
    flight = dict(id=1, date='2027-01-02', std='2027-01-02 02:15:00', sta='2027-01-02 06:30:00',
                  origin_timezone='Asia/Shanghai', dest_timezone='Europe/Rome',
                  origin_lat=40.0801, origin_lon=116.585, dest_lat=45.6306, dest_lon=8.72811)

    def completes(self, **change):
        return flight_tracks.completion(dict(self.flight, **change))

    def test_schedule_is_used_until_something_better_is_known(self):
        self.assertEqual(self.completes(), utc('2027-01-02T05:30'))
        self.assertFalse(flight_tracks.completed(self.flight, utc('2027-01-02T05:29')))
        self.assertTrue(flight_tracks.completed(self.flight, utc('2027-01-02T05:30')))

    def test_late_departure_delays_completion_but_early_one_does_not_advance_it(self):
        self.assertEqual(self.completes(atd='2027-01-02 05:15'), utc('2027-01-02T08:30'))
        self.assertEqual(self.completes(atd='2027-01-02 02:00'), utc('2027-01-02T05:30'))

    def test_recorded_arrival_is_final(self):
        self.assertEqual(self.completes(atd='2027-01-02 05:15', ata='2027-01-02 09:10'), utc('2027-01-02T08:10'))
        self.assertEqual(self.completes(ata='2027-01-02 06:00'), utc('2027-01-02T05:00'))
        self.assertEqual(self.completes(arr_time_actual='2027-01-02 06:00'), utc('2027-01-02T05:00'))

    def test_offset_and_daylight_saving(self):
        self.assertEqual(self.completes(ata='2027-01-02T06:00:00+02:00'), utc('2027-01-02T04:00'))
        self.assertEqual(self.completes(ata='2027-07-02 06:00'), utc('2027-07-02T04:00'))

    def test_missing_or_contradictory_arrival_waits_for_the_flight_to_be_flown(self):
        self.assertEqual(self.completes(std=None, sta=None), utc('2027-01-02T23:00'))
        for sta in (None, 'bad', '2027-01-01 06:30'):
            with self.subTest(sta=sta):
                # Leaves 23:00 local, so the day ends before the flight does.
                late = self.completes(sta=sta, std='2027-01-02 23:00', dest_timezone='Asia/Shanghai')
                self.assertGreater(late, utc('2027-01-03T01:00'))
                self.assertLess(late, utc('2027-01-03T04:00'))

    def test_unknown_timezone_or_date_is_left_to_the_page(self):
        self.assertIsNone(flight_tracks.timing(dict(id=1, date='bad'))['completes_utc'])
        self.assertIsNone(self.completes(dest_timezone='Missing', origin_timezone='Missing'))


class OrderTest(unittest.TestCase):
    def test_real_time_wins_over_local_clock(self):
        # Tokyo to Los Angeles lands before it left by the clock, then connects.
        flights = [dict(id=2, date='2027-01-02', std='2027-01-02 17:00', origin_timezone='Asia/Tokyo'),
                   dict(id=1, date='2027-01-02', std='2027-01-02 12:00', origin_timezone='America/Los_Angeles'),
                   dict(id=3, date='2027-01-03', std='2027-01-03 00:30', origin_timezone='Pacific/Auckland'),
                   dict(id=4, date='bad')]
        for flight in flights:
            flight.update(flight_tracks.timing(flight))
        self.assertEqual([f['id'] for f in flight_tracks.newest_first(flights)], [1, 3, 2, 4])

    def test_actual_departure_and_bare_date(self):
        flight = dict(id=1, date='2027-01-02', origin_timezone='Asia/Tokyo')
        self.assertEqual(flight_tracks.departure(flight), utc('2027-01-01T15:00'))
        flight.update(std='2027-01-02 10:00', atd='2027-01-02 11:00')
        self.assertEqual(flight_tracks.departure(flight), utc('2027-01-02T02:00'))

    def test_related_flights_are_ordered_and_limited(self):
        rows = [dict(id=n, date='2027-01-02', std=f'2027-01-02 {n % 24:02}:{n // 24:02}', atd=None,
                     origin_timezone='UTC') for n in range(60)]
        with patch.object(app, 'query_db', return_value=rows):
            related = app._related_flights('1 = 1', ())
        self.assertEqual(len(related), 50)
        stamps = [f['sort_utc'] for f in related]
        self.assertEqual(stamps, sorted(stamps, reverse=True))


class TrackLookupTest(unittest.TestCase):
    def test_track_refresh_uses_the_airline_icao_number_first(self):
        conn = MagicMock()
        conn.execute.return_value.fetchone.return_value = ('CA', 'CCA')
        with patch.object(app, 'fetch_aeroapi_data', side_effect=[[], [{'found': 1}]]) as fetch:
            found = app._fetch_aeroapi_data_for_number('CA 958', 37, conn, 1, 'a', 'b')
        self.assertEqual(found, [{'found': 1}])
        self.assertEqual([call.args[0] for call in fetch.call_args_list], ['CCA958', 'CA958'])


if __name__ == '__main__':
    unittest.main()
