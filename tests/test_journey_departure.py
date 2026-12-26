import os
import unittest

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

from app import _journey_departure_utc
from flight_tracks import planned_figures


class PlannedFiguresTest(unittest.TestCase):
    # Beijing (PEK) to Milan (MXP)
    flight = dict(date='2027-01-02', std='2027-01-02 02:15:00', sta='2027-01-02 06:30:00',
                  origin_timezone='Asia/Shanghai', dest_timezone='Europe/Rome',
                  origin_lat=40.0801, origin_lon=116.585, dest_lat=45.6306, dest_lon=8.72811)

    def test_duration_crosses_timezones_and_distance_is_great_circle(self):
        planned = planned_figures(self.flight)
        self.assertEqual(planned['duration_planned'], 11 * 60 + 15)
        self.assertAlmostEqual(planned['distance_estimated'], 8060, delta=80)

    def test_next_day_arrival_and_daylight_saving(self):
        overnight = dict(self.flight, std='2027-01-31 21:30', sta='2027-02-01 15:30',
                         origin_timezone='Europe/London', dest_timezone='Asia/Shanghai')
        self.assertEqual(planned_figures(overnight)['duration_planned'], 600)
        clocks_forward = dict(self.flight, std='2027-03-28 00:30', sta='2027-03-28 03:30',
                              origin_timezone='Europe/London', dest_timezone='Europe/London')
        self.assertEqual(planned_figures(clocks_forward)['duration_planned'], 120)

    def test_recorded_values_are_never_replaced(self):
        self.assertEqual(planned_figures(dict(self.flight, duration_scheduled=700, distance=8300)),
                         dict(duration_planned=None, distance_estimated=None, distance_source='route'))

    def test_incomplete_or_impossible_data_gives_no_estimate(self):
        for change in [dict(sta=None), dict(origin_timezone=None), dict(sta='2027-01-01 06:30'), dict(sta='bad')]:
            with self.subTest(change=change):
                self.assertIsNone(planned_figures(dict(self.flight, **change))['duration_planned'])
        self.assertIsNone(planned_figures(dict(self.flight, dest_lat=None))['distance_estimated'])


class JourneyDepartureTest(unittest.TestCase):
    def test_origin_time_and_actual_override(self):
        flight = dict(date='2026-01-02', std='0030', origin_timezone='Asia/Tokyo')
        self.assertEqual(_journey_departure_utc(flight), '2026-01-01T15:30:00+00:00')
        flight['atd'] = '2026-01-02 00:45'
        self.assertEqual(_journey_departure_utc(flight), '2026-01-01T15:45:00+00:00')

    def test_offset_requires_no_airport_timezone(self):
        flight = dict(dep_time_scheduled='2026-01-01T22:30:00-05:00')
        self.assertEqual(_journey_departure_utc(flight), '2026-01-02T03:30:00+00:00')

    def test_uncertain_departures_have_no_countdown(self):
        for flight in [{}, dict(std='2026-01-01'), dict(std='2026-01-01 10:00'),
                       dict(std='2026-01-01 10:00', origin_timezone='Missing'),
                       dict(std='2026-03-08 02:30', origin_timezone='America/New_York'),
                       dict(std='2026-11-01 01:30', origin_timezone='America/New_York')]:
            with self.subTest(flight=flight):
                self.assertIsNone(_journey_departure_utc(flight))
