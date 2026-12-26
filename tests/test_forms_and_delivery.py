import gzip
import json
import os
import unittest
from unittest.mock import MagicMock, patch

from cryptography.fernet import Fernet

os.environ.setdefault('MASTER_SECRET_KEY', Fernet.generate_key().decode())
os.environ.setdefault('FLASK_SECRET_KEY', 'test-only')

import pymysql

import app


class FlightPayloadTest(unittest.TestCase):
    def test_codes_are_cleaned(self):
        self.assertEqual(app.normalize_flight_payload(dict(flight_number=' ca 958', registration='b-2047 ', seat_number='48h', date='2026-12-20')),
                         dict(flight_number='CA958', registration='B-2047', seat_number='48H', date='2026-12-20'))

    def test_partial_edit_needs_no_number_or_date(self):
        self.assertEqual(app.normalize_flight_payload(dict(note='x', distance='')), dict(note='x', distance=None))

    def test_blank_number_or_bad_date_is_refused(self):
        for change in (dict(flight_number=' '), dict(date=''), dict(date='2026-02-30')):
            with self.subTest(change=change), self.assertRaises(ValueError):
                app.normalize_flight_payload(change)


class DeleteTest(unittest.TestCase):
    def delete(self, table, error=None):
        self.conn = MagicMock()
        with app.app.test_request_context(f'/api/{table}/5', method='DELETE'), \
                patch.object(app.database, 'get_db', return_value=self.conn), \
                patch.object(app, 'execute_db', side_effect=error) as execute:
            app.g.user = {'id': 23}
            response = app.app.make_response(app.app.view_functions[f'delete_{table}'](id=5))
        self.execute = execute
        return response

    def test_flight_with_scheduled_updates_can_be_deleted(self):
        self.assertEqual(self.delete('flights').status_code, 200)
        sql, args = self.conn.execute.call_args.args
        self.assertIn('DELETE FROM flight_aeroapi_jobs', sql)
        self.assertEqual(args, (5, 23))
        self.conn.commit.assert_not_called()  # committed together with the flight
        self.assertEqual(self.execute.call_args.args[1], (5, 23))

    def test_library_record_in_use_explains_why(self):
        response = self.delete('airports', pymysql.err.IntegrityError(1451, 'private table names'))
        self.assertEqual(response.status_code, 409)
        self.assertIn('still use', response.get_json()['error'])
        self.assertNotIn('private', response.get_data(as_text=True))
        self.conn.execute.assert_not_called()


class CompressionTest(unittest.TestCase):
    def send(self, data, accept='gzip, br'):
        with app.app.test_request_context('/', headers={'Accept-Encoding': accept}):
            return app.compress_json(app.jsonify(data))

    def test_large_json_is_compressed_and_intact(self):
        data = [{'name': '太原', 'n': n} for n in range(500)]
        response = self.send(data)
        self.assertEqual(response.headers['Content-Encoding'], 'gzip')
        self.assertIn('Accept-Encoding', response.headers['Vary'])
        self.assertEqual(json.loads(gzip.decompress(response.get_data())), data)
        self.assertEqual(int(response.headers['Content-Length']), len(response.get_data()))

    def test_small_or_unsupported_is_left_alone(self):
        self.assertNotIn('Content-Encoding', self.send({'status': 'ok'}).headers)
        for accept in ('', 'gzip;q=0'):
            self.assertNotIn('Content-Encoding', self.send(['x' * 5000], accept).headers)


class InterruptedJobTest(unittest.TestCase):
    def test_only_old_running_jobs_get_a_limited_retry(self):
        conn = MagicMock()
        app.recover_interrupted_aeroapi_jobs(conn)
        sql, args = conn.execute.call_args.args
        self.assertIn("status = 'running'", sql)
        self.assertIn('attempt_count < 4', sql)
        self.assertEqual(args, (60,))


if __name__ == '__main__':
    unittest.main()
