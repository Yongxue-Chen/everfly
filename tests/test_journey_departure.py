import os
import unittest

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

from app import _journey_departure_utc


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
