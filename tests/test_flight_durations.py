"""Every path that writes flight times stores the same timezone-aware durations."""
import inspect
import io
import sqlite3
import unittest
from unittest.mock import patch

from tests.test_flight_integration import SQLITE_SCHEMA, add_flight, app_module
import flight_tracks

app = app_module.app


class SharedConnection:
    """The routes close their connection; the test still needs it afterwards."""
    def __init__(self, conn):
        self.conn = conn

    def __getattr__(self, name):
        return getattr(self.conn, name)

    def close(self):
        pass


class DurationRulesTest(unittest.TestCase):
    def flight(self, **changes):
        return dict(dict(date='2025-11-25', std='2025-11-25T10:35', sta='2025-11-25T14:30',
                         origin_timezone='Europe/London', dest_timezone='Europe/Rome'), **changes)

    def test_wrong_duration_is_corrected_and_right_one_left_alone(self):
        self.assertEqual(flight_tracks.duration_updates(self.flight(duration_scheduled=235)), {'duration_scheduled': 175})
        self.assertEqual(flight_tracks.duration_updates(self.flight(duration_scheduled=175)), {})

    def test_seconds_never_make_the_duration_disagree_with_the_times_shown(self):
        flight = self.flight(std='2025-11-25 10:35:50', sta='2025-11-25 14:30:10')
        self.assertEqual(flight_tracks.duration_options(flight, 'std', 'sta'), [175])
        self.assertEqual(app_module._utc_text_minutes('2025-11-25T10:35:50Z', '2025-11-25T13:30:10Z'), 175)

    def test_unknown_inputs_keep_a_manual_duration_but_contradictions_clear_it(self):
        for change in (dict(sta=None), dict(dest_timezone=None), dict(origin_timezone='')):
            with self.subTest(change=change):
                self.assertEqual(flight_tracks.duration_updates(self.flight(duration_scheduled=90, **change)), {})
        backwards = self.flight(sta='2025-11-24T14:30', duration_scheduled=90)
        self.assertEqual(flight_tracks.duration_updates(backwards), {'duration_scheduled': None})

    def test_repeated_hour_when_clocks_go_back_accepts_either_reading(self):
        flight = self.flight(std='2026-10-25T01:30', sta='2026-10-25T05:00', dest_timezone='Europe/London')
        self.assertEqual(flight_tracks.duration_options(flight, 'std', 'sta'), [270, 210])
        self.assertEqual(flight_tracks.duration_updates(dict(flight, duration_scheduled=210)), {})
        self.assertEqual(flight_tracks.duration_updates(dict(flight, duration_scheduled=100)), {'duration_scheduled': 270})


class DurationWritePathsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:', check_same_thread=False)
        self.db.executescript(SQLITE_SCHEMA)
        self.db.execute("INSERT INTO airports VALUES (3, 7, 'London Heathrow', 'LHR', 'Europe/London', NULL)")
        shared = SharedConnection(self.db)
        self.schedule = patch.object(app_module, 'safely_schedule_flight_aeroapi_jobs').start()
        patch.object(app_module, '_safely_auto_update_new_flight').start()
        patch.object(app_module.database, 'get_db', return_value=shared).start()
        self.addCleanup(patch.stopall)

    def call(self, endpoint, *args, **request):
        with app.test_request_context('/', method='POST', **request):
            app_module.g.user = {'id': 7}
            response = inspect.unwrap(app.view_functions[endpoint])(*args)
            return response[0] if isinstance(response, tuple) else response

    def stored(self, flight_id):
        return self.db.execute('SELECT duration_scheduled, duration_actual FROM flights WHERE id = ?', (flight_id,)).fetchone()

    def test_create_ignores_a_wrong_submitted_duration(self):
        item = self.call('create_flights', json=dict(
            date='2025-11-25', flight_number='AB1', origin_airport_id=3, dest_airport_id=1,
            std='2025-11-25T10:35', sta='2025-11-25T14:30', duration_scheduled=235)).get_json()
        self.assertEqual(item['duration_scheduled'], 175)

    def test_edit_recalculates_for_new_times_and_new_airports_and_reschedules_jobs(self):
        fid = add_flight(self.db, duration_scheduled=80)
        self.call('update_flights', fid, json=dict(sta='2099-12-20T16:30', duration_scheduled=80))
        self.assertEqual(self.stored(fid)[0], 110)
        self.call('update_flights', fid, json=dict(origin_airport_id=3))
        self.assertEqual(self.stored(fid)[0], 50)
        self.assertEqual(self.schedule.call_count, 2)

    def test_removing_a_time_removes_its_duration_only(self):
        fid = add_flight(self.db, atd='2099-12-20 14:50:00', ata='2099-12-20 15:50:00', duration_scheduled=80, duration_actual=60)
        self.call('update_flights', fid, json=dict(ata='', duration_actual=60))
        self.assertEqual(self.stored(fid), (80, None))

    def test_airport_timezone_correction_updates_its_flights(self):
        fid = add_flight(self.db, duration_scheduled=80)
        self.call('update_airports', 2, json=dict(timezone='Europe/London'))
        self.assertEqual(self.stored(fid)[0], 140)
        self.schedule.assert_not_called()

    def test_schedule_refresh_updates_the_duration_with_the_times(self):
        fid = add_flight(self.db, duration_scheduled=80)
        flight = ('LH247', '2099-12-20', 1, 2, '2099-12-20 14:40:00', None, '2099-12-20 16:00:00', None)
        sched = dict(scheduled_out='2099-12-20T13:40:00Z', scheduled_in='2099-12-20T15:30:00Z')
        with patch.object(app_module, 'fetch_aeroapi_schedule', return_value=[sched]), \
                patch.object(app_module, 'select_schedule_candidate', return_value=sched), \
                patch.object(app_module, '_get_airport_codes', return_value=set()), \
                patch.object(app_module, '_collect_schedule_related_updates', return_value=([], [])), \
                patch.object(app_module, 'sync_aeroapi_operating_identity', return_value=None):
            app_module._run_schedule_update(flight, 'LH247', '2099-12-20', self.db, 7, fid, False, True)
        self.assertEqual(self.stored(fid)[0], 110)

    def test_import_uses_airport_timezones(self):
        text = 'date,flight_number,origin_airport_id,dest_airport_id,std,sta,duration_scheduled\n' \
               '2025-11-25,AB1,3,1,2025-11-25 10:35,2025-11-25 14:30,235\n'
        with patch.object(app_module, 'query_db', return_value=[]):
            result = self.call('import_csv', 'flights', data={'file': (io.BytesIO(text.encode()), 'flights.csv')},
                               content_type='multipart/form-data').get_json()
        row = self.db.execute("SELECT duration_scheduled FROM flights WHERE flight_number = 'AB1'").fetchone()
        self.assertEqual(row, (175,), result)

    def test_form_preview_uses_the_same_calculation(self):
        body = dict(start='2025-11-25T10:35', end='2025-11-25T14:30', origin_id=3, dest_id=1)
        self.assertEqual(self.call('calculate_duration', json=body).get_json(), {'minutes': 175})
        self.assertEqual(self.call('calculate_duration', json=dict(body, end='2025-11-24T14:30')).get_json(), {'minutes': None})


if __name__ == '__main__':
    unittest.main()
