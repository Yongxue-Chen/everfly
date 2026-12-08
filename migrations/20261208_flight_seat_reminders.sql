-- Delivery receipts for departure and arrival reminders. Each booking gets two phases.
CREATE TABLE IF NOT EXISTS flight_seat_reminders (
    user_id       INT NOT NULL,
    flight_id     INT NOT NULL,
    flight_date   VARCHAR(20) NOT NULL,
    flight_number VARCHAR(30) NOT NULL,
    phase         VARCHAR(20) NOT NULL,
    sent_at       DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, flight_id, flight_date, flight_number, phase),
    CONSTRAINT fk_seat_reminder_flight FOREIGN KEY (flight_id, user_id)
        REFERENCES flights (id, user_id) ON DELETE CASCADE
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
