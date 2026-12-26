import os
import unittest
from datetime import datetime, timezone
from unittest.mock import patch

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

import app
import data_quality

NOW = datetime(2026, 12, 26, tzinfo=timezone.utc)


def codes(issues, level=None):
    return {item['code'] for item in issues if level in (None, item['level'])}


class FlightChecks(unittest.TestCase):
    # Manchester to Milan: 1,168 km, two hours ten.
    flight = dict(id=1, flight_number='FR1', date='2026-12-20', airline_id=1, aircraft_model_id=1, registration='X',
                  origin_airport_id=1, dest_airport_id=2, origin_code='MAN', dest_code='MXP',
                  origin_timezone='Europe/London', dest_timezone='Europe/Rome',
                  origin_lat=53.35, origin_lon=-2.27, dest_lat=45.63, dest_lon=8.73,
                  std='2026-12-20 06:00:00', sta='2026-12-20 09:10:00', atd='2026-12-20 06:05', ata='2026-12-20 09:05',
                  duration_scheduled=130, duration_actual=120, distance=1168, seat_number='1A', flight_class='Economy',
                  origin_terminal='T1', dest_terminal='T1')

    def check(self, **change):
        return data_quality.flight_issues(dict(self.flight, **change), NOW, {1, 2})

    def test_complete_flight_passes(self):
        self.assertEqual(self.check(), [])

    def test_contradictions(self):
        for change, code in [
            (dict(ata='2026-12-20 06:30', duration_actual=None), 'actual_order'),
            (dict(sta='2026-12-19 09:10', duration_scheduled=None), 'scheduled_order'),
            (dict(duration_actual=300), 'actual_duration'),
            (dict(ata='2026-12-20 07:35', duration_actual=30), 'actual_too_fast'),
            (dict(ata='2026-12-20 19:05', duration_actual=720), 'actual_too_slow'),
            (dict(date='2026-12-19'), 'date_mismatch'),
            (dict(std='soon', duration_scheduled=None), 'std_unreadable'),
            (dict(atd='2026-12-18 06:05', ata='2026-12-18 09:05'), 'departure_shift'),
            (dict(atd='2026-12-26 06:05', ata='2026-12-26 09:05'), 'atd_future'),
            (dict(dest_airport_id=1), 'same_airport'),
            (dict(distance=500), 'distance_short'), (dict(distance=11680), 'distance_long'),
        ]:
            with self.subTest(code=code):
                self.assertIn(code, codes(self.check(**change), 'problem'))

    def test_ordinary_variation_is_not_a_problem(self):
        for change in [dict(distance=1305), dict(atd='2026-12-20 05:20', ata='2026-12-20 08:20'),
                       dict(atd='2026-12-20 16:00', ata='2026-12-20 19:00')]:
            with self.subTest(change=change):
                self.assertEqual(self.check(**change), [])

    def test_daylight_saving_repeat_accepts_either_duration(self):
        base = dict(date='2026-10-25', std='2026-10-25 01:30', sta='2026-10-25 05:00', atd='2026-10-25 01:30', ata='2026-10-25 05:00')
        for minutes in (210 - 60, 210):
            found = codes(self.check(**base, duration_scheduled=minutes, duration_actual=minutes))
            self.assertFalse(found & {'scheduled_duration', 'actual_duration'}, found)

    def test_missing_and_optional_levels(self):
        found = self.check(registration='', ata=None, duration_actual=None, aircraft_model_id=None, distance=None,
                           seat_number=None, seat_type='', flight_class=None, dest_terminal='')
        self.assertEqual(codes(found, 'missing'), {'registration', 'actual_times', 'aircraft', 'distance'})
        self.assertEqual(codes(found, 'optional'), {'seat', 'cabin', 'terminal'})
        self.assertIn('No arrival terminal', [item['text'] for item in found])

    def test_terminal_only_matters_where_there_are_several(self):
        flight = dict(self.flight, dest_terminal='')
        self.assertEqual(data_quality.flight_issues(flight, NOW, {1}), [])

    def test_upcoming_flight_only_needs_its_schedule(self):
        future = dict(date='2027-01-20', std='2027-01-20 06:00', sta='2027-01-20 09:10', atd=None, ata=None,
                      duration_actual=None, distance=None, registration=None, aircraft_model_id=None, seat_number=None)
        self.assertEqual(self.check(**future), [])
        self.assertEqual(codes(self.check(**dict(future, sta=None, duration_scheduled=None))), {'scheduled_times'})

    def test_bare_flight_does_not_fail(self):
        found = data_quality.check_flights([dict(id=1), dict(id=2, date='bad', std='x', distance='y')], [], NOW)
        self.assertIn('date', codes(found[1]))
        self.assertIn('std_unreadable', codes(found[2]))

    def test_flights_are_compared_with_each_other(self):
        twin = dict(self.flight, id=2)
        overlap = dict(self.flight, id=3, flight_number='FR2', std='2026-12-20 08:00', atd=None, ata=None)
        far = dict(self.flight, id=4, flight_number='FR3', std='2026-12-21 08:00', sta='2026-12-21 11:00', atd=None, ata=None)
        found = data_quality.sequence_issues([self.flight, twin])
        self.assertEqual([codes(found[1]), codes(found[2])], [{'duplicate'}] * 2)
        self.assertEqual(codes(data_quality.sequence_issues([self.flight, overlap])[3]), {'overlap'})
        self.assertEqual(codes(data_quality.sequence_issues([far, self.flight])[4], 'optional'), {'unrecorded_trip'})
        back = dict(far, origin_lat=45.63, origin_lon=8.73)
        self.assertEqual(data_quality.sequence_issues([self.flight, back]), {})

    def test_automatic_update_that_needs_a_person(self):
        job = lambda **change: dict(flight_id=1, job_type='post_arrival_fill', status='failed', idle_minutes=0, **change)
        waiting = dict(self.flight, ata=None)
        self.assertEqual(data_quality.job_issue(job(), waiting, NOW)['code'], 'update_failed')
        self.assertIsNone(data_quality.job_issue(job(), self.flight, NOW))
        self.assertIsNone(data_quality.job_issue(dict(job(), status='running', idle_minutes=5), waiting, NOW))
        self.assertEqual(data_quality.job_issue(dict(job(), status='running', idle_minutes=90), waiting, NOW)['code'], 'update_stuck')
        self.assertIsNone(data_quality.job_issue(dict(job(), job_type='preflight_fill'), self.flight, NOW))


class LibraryChecks(unittest.TestCase):
    city = dict(id=1, name='Beijing', country='China', country_code='CN', continent='Asia', timezone='Asia/Shanghai')
    airport = dict(id=1, name='Capital', iata_code='PEK', icao_code='ZBAA', city_id=1, lat=40.08, lon=116.58, timezone='Asia/Shanghai')

    def airports(self, *rows):
        return data_quality.check_airports([dict(self.airport, **row) for row in rows], [self.city], NOW)

    def test_airports(self):
        self.assertEqual(self.airports({}), {})
        # Western China keeps Beijing time, two hours from the sun.
        self.assertEqual(self.airports(dict(lon=87.47)), {})
        for change, code in [(dict(lon=-116.58), 'timezone_position'), (dict(lat=0, lon=0), 'coordinates_invalid'),
                             (dict(lat=140), 'coordinates_invalid'), (dict(timezone='Mars/Base'), 'timezone_invalid'),
                             (dict(timezone='Asia/Tokyo'), 'timezone_city'), (dict(iata_code='PEKX'), 'iata_code_format'),
                             (dict(lat=None), 'coordinates'), (dict(city_id=9), 'city'), (dict(timezone=''), 'timezone')]:
            with self.subTest(code=code):
                self.assertIn(code, codes(self.airports(change)[1]))
        self.assertEqual({key: codes(value) for key, value in self.airports({}, dict(id=2)).items()},
                         {1: {'duplicate'}, 2: {'duplicate'}})

    def test_date_line_is_not_a_mismatch(self):
        found = data_quality.check_airports([dict(self.airport, lon=-171.7, timezone='Pacific/Apia', city_id=None)], [], NOW)
        self.assertEqual(codes(found[1]), {'city'})

    def test_other_libraries(self):
        self.assertEqual(data_quality.check_cities([self.city]), {})
        self.assertEqual(codes(data_quality.check_cities([dict(self.city, continent=None, country_code='CHN')])[1]),
                         {'continent', 'country_code_format'})
        airline = dict(id=1, iata_code='CA', icao_code='CCA', logo_url='x', country='China', website_url='x')
        self.assertEqual(data_quality.check_airlines([airline]), {})
        self.assertEqual(codes(data_quality.check_airlines([dict(airline, icao_code='', logo_url=None)])[1]), {'icao_code', 'logo'})
        model = dict(id=1, manufacturer='Airbus', model='320', series='200', subtype=None, name='320-214')
        self.assertEqual(data_quality.check_aircraft([model, dict(model, id=2, name='320-251')]), {})
        self.assertEqual(set(data_quality.check_aircraft([model, dict(model, id=2)])), {1, 2})


class EndpointTest(unittest.TestCase):
    def test_report_is_scoped_to_the_user(self):
        rows = {'airports': [LibraryChecks.airport], 'cities': [LibraryChecks.city]}
        with app.app.test_request_context('/api/data-quality'), \
                patch.object(app, '_detailed_flights', return_value=[dict(FlightChecks.flight, registration=None)]) as flights, \
                patch.object(app.database, 'get_db'), \
                patch.object(app, 'query_db', side_effect=lambda sql, args: next((v for k, v in rows.items() if f'FROM {k} ' in sql), [])) as query:
            app.g.user = {'id': 23}
            data = app.get_data_quality.__wrapped__().get_json()
        self.assertEqual(flights.call_args.args[1], 23)
        self.assertTrue(all(call.args[1] == (23,) and 'user_id = ?' in call.args[0] for call in query.call_args_list))
        self.assertEqual(data['checked'], dict(flights=1, airports=1, cities=1, airlines=0, aircraft_models=0))
        self.assertEqual([(r['type'], r['id'], r['issues'][0]['code']) for r in data['records']], [('flights', 1, 'registration')])

    def test_requires_login(self):
        self.assertEqual(app.app.test_client().get('/api/data-quality').status_code, 302)


if __name__ == '__main__':
    unittest.main()
