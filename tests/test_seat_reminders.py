import sqlite3
import unittest
from datetime import datetime, timezone

from seat_reminders import due_reminders


class SeatReminderTests(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(':memory:')
        self.addCleanup(self.conn.close)
        self.conn.executescript("""
            CREATE TABLE flights (
                id INTEGER, user_id INTEGER, date TEXT, flight_number TEXT,
                std TEXT, dep_time_scheduled TEXT, atd TEXT, dep_time_actual TEXT,
                ata TEXT, arr_time_actual TEXT, origin_airport_id INTEGER, dest_airport_id INTEGER,
                seat_number TEXT, seat_type TEXT, sta TEXT, arr_time_scheduled TEXT,
                origin_terminal TEXT, dest_terminal TEXT
            );
            CREATE TABLE airports (id INTEGER, user_id INTEGER, timezone TEXT, iata_code TEXT);
            CREATE TABLE flight_seat_reminders (
                user_id INTEGER, flight_id INTEGER, flight_date TEXT, flight_number TEXT, phase TEXT
            );
            INSERT INTO airports VALUES (1, 7, 'Asia/Tokyo', 'HND'), (2, 7, 'Europe/London', 'LHR');
            INSERT INTO flights VALUES (
                42, 7, '2026-12-22', 'XX12', '2026-12-22 00:30:00', NULL, NULL, NULL,
                NULL, NULL, 1, 2, '12A', '', '2026-12-22 06:15:00', NULL, 'T3', 'T5'
            );
        """)

    def due_at(self, utc_time, include_departure=False):
        now = datetime.fromisoformat(utc_time).replace(tzinfo=timezone.utc)
        return due_reminders(self.conn, 7, now, include_departure=include_departure)

    def test_departure_notice_is_due_three_hours_before_even_with_complete_seat(self):
        self.conn.execute("UPDATE flights SET seat_type = 'Window'")
        self.assertEqual([], self.due_at('2026-12-21T12:29:59', include_departure=True))
        self.assertEqual([], self.due_at('2026-12-21T12:30:00'))
        [reminder] = self.due_at('2026-12-21T12:30:00', include_departure=True)
        self.assertEqual('flight_departure', reminder['phase'])
        self.assertEqual('2026-12-22 00:30', reminder['departure_local'])
        self.assertEqual('2026-12-22 06:15', reminder['arrival_local'])
        self.assertEqual(('T3', 'T5'), (reminder['origin_terminal'], reminder['dest_terminal']))
        self.assertEqual([], self.due_at('2026-12-21T14:30:00', include_departure=True))

    def test_departure_notice_deduplicates_and_keeps_the_seat_reminder(self):
        self.conn.execute("INSERT INTO flight_seat_reminders VALUES (7, 42, '2026-12-22', 'XX12', 'flight_departure')")
        self.assertEqual([], self.due_at('2026-12-21T12:35:00', include_departure=True))
        [reminder] = self.due_at('2026-12-21T14:30:00', include_departure=True)
        self.assertEqual('pre_departure', reminder['phase'])

    def test_departure_uses_one_hour_window_and_origin_time_zone(self):
        self.assertEqual([], self.due_at('2026-12-21T14:29:59'))
        [reminder] = self.due_at('2026-12-21T14:30:00')
        self.assertEqual('pre_departure', reminder['phase'])
        self.assertEqual(['seat_type'], reminder['missing'])
        self.assertEqual([], self.due_at('2026-12-21T15:30:00'))

    def test_arrival_requires_actual_time_and_rechecks_incomplete_seat(self):
        self.assertEqual([], self.due_at('2026-12-22T05:00:00'))
        self.conn.execute("UPDATE flights SET ata = '2026-12-22 04:30:00'")
        self.conn.execute("INSERT INTO flight_seat_reminders VALUES (7, 42, '2026-12-22', 'XX12', 'pre_departure')")
        self.assertEqual([], self.due_at('2026-12-22T04:29:59'))
        self.assertEqual('post_arrival', self.due_at('2026-12-22T05:00:00')[0]['phase'])
        self.conn.execute("UPDATE flights SET seat_type = 'Window'")
        self.assertEqual([], self.due_at('2026-12-22T05:00:00'))

    def test_receipt_is_scoped_to_booking_and_phase(self):
        self.conn.execute("INSERT INTO flight_seat_reminders VALUES (7, 42, '2026-12-22', 'XX12', 'pre_departure')")
        self.assertEqual([], self.due_at('2026-12-21T15:00:00'))
        self.conn.execute("UPDATE flights SET flight_number = 'XX13'")
        self.assertEqual('XX13', self.due_at('2026-12-21T15:00:00')[0]['flight_number'])

    def test_early_departure_suppresses_pre_departure_reminder(self):
        self.conn.execute("UPDATE flights SET atd = '2026-12-22 00:00:00'")
        self.assertEqual([], self.due_at('2026-12-21T15:05:00'))
