import os
import sys
import sqlite3
from unittest.mock import patch
import unittest
from datetime import datetime, timedelta

import pytz


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

os.environ.setdefault("FLASK_SECRET_KEY", "test-secret")
os.environ.setdefault("MASTER_SECRET_KEY", "yQfOtmNHMhk_0T_Bq0ZyJPBC5nTrwT4GrIaeAt1CexM=")

import app as app_module
from app import (  # noqa: E402
    build_aeroapi_job_specs,
    build_aeroapi_unknown_timezone_window,
    calculate_post_arrival_aeroapi_run_at,
    calculate_preflight_aeroapi_run_at,
    next_post_arrival_retry_at,
)


class AeroApiSchedulerTest(unittest.TestCase):
    def test_preflight_run_is_before_earliest_worldwide_flight_date(self):
        run_at = calculate_preflight_aeroapi_run_at("2026-07-03")

        self.assertEqual(
            pytz.utc.localize(datetime(2026, 7, 2, 9, 30, 0)),
            run_at,
        )

    def test_unknown_timezone_window_covers_all_possible_local_departure_times(self):
        now_utc = pytz.utc.localize(datetime(2026, 7, 1, 12, 0, 0))

        start, end = build_aeroapi_unknown_timezone_window("2026-07-03", now_utc=now_utc)

        self.assertEqual("2026-07-02T10:00:00Z", start)
        self.assertEqual("2026-07-03T12:00:00Z", end)

    def test_unknown_timezone_window_is_clamped_to_two_day_api_future_limit(self):
        now_utc = pytz.utc.localize(datetime(2026, 7, 1, 12, 0, 0))

        start, end = build_aeroapi_unknown_timezone_window("2026-07-04", now_utc=now_utc)

        self.assertEqual("2026-07-03T10:00:00Z", start)
        self.assertEqual("2026-07-03T12:00:00Z", end)


    def test_post_arrival_run_uses_destination_timezone_plus_one_hour(self):
        run_at = calculate_post_arrival_aeroapi_run_at(
            "2026-07-03 20:00:00",
            "Asia/Shanghai",
        )

        self.assertEqual(
            pytz.utc.localize(datetime(2026, 7, 3, 13, 0, 0)),
            run_at,
        )

    def test_job_specs_include_preflight_and_post_arrival_when_arrival_exists(self):
        specs = build_aeroapi_job_specs({
            "id": 42,
            "user_id": 7,
            "date": "2026-07-03",
            "sta": "2026-07-03 20:00:00",
            "arr_time_scheduled": None,
            "dest_timezone": "Asia/Shanghai",
        })

        self.assertEqual(["preflight_fill", "post_arrival_fill"], [spec["job_type"] for spec in specs])
        self.assertEqual(pytz.utc.localize(datetime(2026, 7, 2, 9, 30, 0)), specs[0]["run_at_utc"])
        self.assertEqual(pytz.utc.localize(datetime(2026, 7, 3, 13, 0, 0)), specs[1]["run_at_utc"])


    def test_schema_declares_aeroapi_job_table(self):
        with open(os.path.join(ROOT, "schema_mysql.sql"), encoding="utf-8") as fh:
            schema = fh.read()

        self.assertIn("CREATE TABLE IF NOT EXISTS flight_aeroapi_jobs", schema)
        self.assertIn("UNIQUE KEY uq_aeroapi_job_flight_type", schema)

    def test_app_exposes_scheduler_hooks(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as fh:
            source = fh.read()

        self.assertIn("def migrate_flight_aeroapi_jobs", source)
        self.assertIn("def schedule_flight_aeroapi_jobs", source)
        self.assertIn("def run_due_aeroapi_jobs", source)
        self.assertIn("/api/internal/aeroapi_jobs/run", source)


    def test_runner_reschedules_jobs_after_aeroapi_update(self):
        with open(os.path.join(ROOT, "app.py"), encoding="utf-8") as fh:
            source = fh.read()

        runner = source.split("def run_due_aeroapi_jobs", 1)[1].split("@app.route('/api/internal/aeroapi_jobs/run'", 1)[0]
        self.assertIn("schedule_flight_aeroapi_jobs(conn, uid, flight_id)", runner)

    def test_post_arrival_retry_uses_limited_progressive_delays(self):
        base = pytz.utc.localize(datetime(2026, 7, 3, 15, 0, 0))

        self.assertEqual(base + timedelta(hours=1), next_post_arrival_retry_at(base, 1))
        self.assertEqual(base + timedelta(hours=2), next_post_arrival_retry_at(base, 2))
        self.assertEqual(base + timedelta(hours=4), next_post_arrival_retry_at(base, 3))


class ReconciliationTest(unittest.TestCase):
    def setUp(self):
        self.now = pytz.utc.localize(datetime(2026, 7, 3, 1))
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.executescript("""
            CREATE TABLE flights (id, user_id, date, sta, arr_time_scheduled, dest_airport_id,
                                  atd, dep_time_actual, ata, arr_time_actual);
            CREATE TABLE airports (id, user_id, timezone);
            CREATE TABLE flight_aeroapi_jobs (id INTEGER PRIMARY KEY, flight_id, user_id,
                job_type, status DEFAULT 'pending', run_at_utc, attempt_count DEFAULT 0);
            INSERT INTO airports VALUES (4, 9, 'Europe/London'), (4, 7, 'Asia/Shanghai');
            INSERT INTO flights VALUES (42, 7, '2026-07-05', '2026-07-05 18:30:00',
                                       NULL, 4, NULL, NULL, NULL, NULL);
            INSERT INTO flight_aeroapi_jobs (flight_id,user_id,job_type,run_at_utc)
                VALUES (42,7,'preflight_fill','2026-07-04 09:30:00');
        """)

    def repair(self):
        with patch.object(app_module, '_upsert_aeroapi_job') as write:
            count = app_module.reconcile_aeroapi_jobs(self.db, self.now)
            self.assertEqual(count, write.call_count)
            return [call.args[1] for call in write.call_args_list]

    def test_fill_missing_job_then_noop_and_follow_changed_sta(self):
        job, = self.repair()
        self.assertEqual((job['user_id'], job['flight_id'], job['job_type']), (7,42,'post_arrival_fill'))
        self.assertEqual(str(job['run_at_utc']), '2026-07-05 11:30:00+00:00')
        self.db.execute("INSERT INTO flight_aeroapi_jobs (flight_id,user_id,job_type,run_at_utc) VALUES (42,7,'post_arrival_fill','2026-07-05 11:30:00')")
        self.assertEqual(self.repair(), [])
        self.db.execute("UPDATE flights SET sta='2026-07-05 20:30:00'")
        self.assertEqual(str(self.repair()[0]['run_at_utc']), '2026-07-05 13:30:00+00:00')

    def test_never_reopen_or_move_protected_jobs(self):
        self.db.execute("INSERT INTO flight_aeroapi_jobs (flight_id,user_id,job_type) VALUES (42,7,'post_arrival_fill')")
        for state in ('done','running','failed','retry','manual_required'):
            self.db.execute("UPDATE flight_aeroapi_jobs SET status=?, run_at_utc=NULL", (state,))
            self.assertEqual(self.repair(), [])

    def test_overnight_and_completed_flights(self):
        self.db.execute("UPDATE flights SET date='2026-07-02', sta='2026-07-03 15:00:00'")
        self.assertEqual([j['job_type'] for j in self.repair()], ['post_arrival_fill'])
        self.db.execute("UPDATE flights SET ata=sta")
        self.assertEqual(self.repair(), [])

    def test_first_lookup_rechecks_schedule_even_without_changes(self):
        with app_module.app.test_request_context(), patch.object(app_module.database, 'get_db', return_value=self.db), \
                patch.object(app_module, 'update_single_flight_from_aeroapi', return_value={}), \
                patch.object(app_module, 'safely_schedule_flight_aeroapi_jobs') as schedule:
            app_module.g.user = {'id': 7}
            app_module._safely_auto_update_new_flight(42)
            schedule.assert_called_once_with(self.db, 7, 42)

    def test_lost_claim_does_not_call_provider(self):
        self.db.execute("UPDATE flight_aeroapi_jobs SET run_at_utc='2026-07-02 01:00:00'")
        self.db.execute("CREATE TRIGGER lost BEFORE UPDATE ON flight_aeroapi_jobs BEGIN SELECT RAISE(IGNORE); END")
        with app_module.app.test_request_context(), patch.object(app_module.database, 'get_db', return_value=self.db), \
                patch.object(app_module, 'reconcile_aeroapi_jobs', return_value=0), \
                patch.object(app_module, 'update_single_flight_from_aeroapi') as fetch:
            result = app_module.run_due_aeroapi_jobs(now_utc=self.now)
            self.assertEqual(result['processed'], 0)
            fetch.assert_not_called()


if __name__ == "__main__":
    unittest.main()
