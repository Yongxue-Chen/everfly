-- ============================================================
-- FlightLog MySQL Schema
-- Character set: utf8mb4 / utf8mb4_unicode_ci
-- Multi-tenant: all data tables carry user_id
-- ============================================================

-- Shared auth table (one row per registered user)
CREATE TABLE IF NOT EXISTS users (
    id                  INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    username            VARCHAR(255) NOT NULL UNIQUE,
    password_hash       VARCHAR(255) NOT NULL,
    db_filename         VARCHAR(500),           -- kept for reference only, not used at runtime after Phase 2
    api_key_encrypted   TEXT,
    auth_epoch          INT NOT NULL DEFAULT 0  -- bumped on password change; invalidates old session cookies
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

-- ---- Per-user data tables (all carry user_id) ---------------

CREATE TABLE IF NOT EXISTS cities (
    id              INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id         INT NOT NULL,
    name            VARCHAR(255) NOT NULL,
    country         VARCHAR(255),
    country_code    VARCHAR(10),
    timezone        VARCHAR(100),
    continent       VARCHAR(50),
    UNIQUE KEY uq_cities_id_user (id, user_id),
    INDEX idx_cities_user (user_id),
    CONSTRAINT fk_cities_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS airports (
    id          INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id     INT NOT NULL,
    name        VARCHAR(255) NOT NULL,
    iata_code   VARCHAR(10),
    icao_code   VARCHAR(10),
    city_id     INT,
    lat         DECIMAL(10, 6),
    lon         DECIMAL(10, 6),
    timezone    VARCHAR(100),
    terminals   TEXT,
    UNIQUE KEY uq_airports_id_user (id, user_id),
    UNIQUE KEY uq_airport_iata (user_id, iata_code),
    INDEX idx_airports_user (user_id),
    INDEX idx_airports_city_user (city_id, user_id),
    CONSTRAINT fk_airports_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT fk_airports_city_tenant FOREIGN KEY (city_id, user_id) REFERENCES cities (id, user_id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS airlines (
    id                      INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id                 INT NOT NULL,
    name                    VARCHAR(255) NOT NULL,
    iata_code               VARCHAR(10),
    icao_code               VARCHAR(10),
    callsign                VARCHAR(100),
    country                 VARCHAR(255),
    logo_url                TEXT,
    logo_source_url         TEXT,
    logo_file_id            VARCHAR(255),
    frequent_flyer_program  VARCHAR(100),
    frequent_flyer_id       VARCHAR(100),
    website_url             TEXT,
    alliance                VARCHAR(100),
    UNIQUE KEY uq_airlines_id_user (id, user_id),
    INDEX idx_airlines_user (user_id),
    CONSTRAINT fk_airlines_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS aircraft_models (
    id              INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id         INT NOT NULL,
    manufacturer    VARCHAR(255) NOT NULL,
    model           VARCHAR(255) NOT NULL,
    series          VARCHAR(100),
    subtype         VARCHAR(100),
    tags_generation TEXT,
    tags_engine     TEXT,
    tags_winglets   TEXT,
    tags_config     TEXT,
    name            VARCHAR(255),
    UNIQUE KEY uq_aircraft_models_id_user (id, user_id),
    INDEX idx_aircraft_user (user_id),
    CONSTRAINT fk_aircraft_models_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS flights (
    id                  INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id             INT NOT NULL,
    date                VARCHAR(20) NOT NULL,
    flight_number       VARCHAR(30) NOT NULL,
    airline_id          INT,
    aircraft_model_id   INT,
    origin_airport_id   INT,
    dest_airport_id     INT,
    dep_time_scheduled  VARCHAR(50),
    arr_time_scheduled  VARCHAR(50),
    dep_time_actual     VARCHAR(50),
    arr_time_actual     VARCHAR(50),
    seat_number         VARCHAR(20),
    seat_type           VARCHAR(20),
    flight_class        VARCHAR(50),
    reason              VARCHAR(255),
    note                TEXT,
    origin_terminal     VARCHAR(50),
    dest_terminal       VARCHAR(50),
    tag_generation      VARCHAR(100),
    tag_winglets        VARCHAR(100),
    tag_config          VARCHAR(100),
    registration        VARCHAR(20),
    distance            INT,
    duration_scheduled  INT,
    duration_actual     INT,
    std                 VARCHAR(50),
    atd                 VARCHAR(50),
    sta                 VARCHAR(50),
    ata                 VARCHAR(50),
    UNIQUE KEY uq_flights_id_user (id, user_id),
    INDEX idx_flights_user (user_id),
    INDEX idx_flights_date (date),
    INDEX idx_flights_airline_user (airline_id, user_id),
    INDEX idx_flights_aircraft_user (aircraft_model_id, user_id),
    INDEX idx_flights_origin_user (origin_airport_id, user_id),
    INDEX idx_flights_dest_user (dest_airport_id, user_id),
    CONSTRAINT fk_flights_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT fk_flights_airline_tenant FOREIGN KEY (airline_id, user_id) REFERENCES airlines (id, user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_flights_aircraft_tenant FOREIGN KEY (aircraft_model_id, user_id) REFERENCES aircraft_models (id, user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_flights_origin_tenant FOREIGN KEY (origin_airport_id, user_id) REFERENCES airports (id, user_id) ON DELETE RESTRICT,
    CONSTRAINT fk_flights_dest_tenant FOREIGN KEY (dest_airport_id, user_id) REFERENCES airports (id, user_id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS flight_aliases (
    id                  INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id             INT NOT NULL,
    flight_id           INT NOT NULL,
    flight_number       VARCHAR(30) NOT NULL,
    alias_type          VARCHAR(30) NOT NULL DEFAULT 'codeshare',
    airline_id          INT,
    is_booked_number    BOOLEAN NOT NULL DEFAULT FALSE,
    source              VARCHAR(30) NOT NULL DEFAULT 'manual',
    created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_flight_alias_number (flight_id, user_id, flight_number),
    INDEX idx_flight_alias_user (user_id),
    INDEX idx_flight_alias_airline_user (airline_id, user_id),
    CONSTRAINT fk_flight_alias_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT fk_flight_alias_flight_tenant FOREIGN KEY (flight_id, user_id) REFERENCES flights (id, user_id) ON DELETE CASCADE,
    CONSTRAINT fk_flight_alias_airline_tenant FOREIGN KEY (airline_id, user_id) REFERENCES airlines (id, user_id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS flight_aeroapi_jobs (
    id                  INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id             INT NOT NULL,
    flight_id           INT NOT NULL,
    job_type            VARCHAR(40) NOT NULL,
    run_at_utc          DATETIME NOT NULL,
    status              VARCHAR(30) NOT NULL DEFAULT 'pending',
    attempt_count       INT NOT NULL DEFAULT 0,
    last_error          TEXT,
    last_result_summary TEXT,
    created_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at          DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    UNIQUE KEY uq_aeroapi_job_flight_type (flight_id, job_type),
    INDEX idx_aeroapi_jobs_due (status, run_at_utc),
    INDEX idx_aeroapi_jobs_user (user_id),
    CONSTRAINT fk_aeroapi_jobs_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT,
    CONSTRAINT fk_aeroapi_jobs_flight_tenant FOREIGN KEY (flight_id, user_id) REFERENCES flights (id, user_id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS internal_flight_requests (
 request_key VARCHAR(128) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
 username VARCHAR(191) NOT NULL,
 payload_hash CHAR(64) NOT NULL,
 flight_id BIGINT NOT NULL,
 created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
 PRIMARY KEY (request_key, username)
) ENGINE=InnoDB;

-- ---- Integration (see migrations/20261026_flight_integration.sql) ----

CREATE TABLE IF NOT EXISTS flight_external_refs (
    id          INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id     INT NOT NULL,
    flight_id   INT NOT NULL,
    service     VARCHAR(40) NOT NULL,
    external_id VARCHAR(160) NOT NULL,
    created_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    UNIQUE KEY uq_flight_ext_ref (user_id, service, external_id),
    INDEX idx_flight_ext_ref_flight (user_id, flight_id),
    CONSTRAINT fk_flight_ext_ref_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS flight_events (
    id            BIGINT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id       INT NOT NULL,
    flight_id     INT NOT NULL,
    event_type    VARCHAR(40) NOT NULL,
    changes_json  JSON NOT NULL,
    snapshot_json JSON NOT NULL,
    created_at    DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_flight_events_user (user_id, id),
    CONSTRAINT fk_flight_events_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS cancelled_flights (
    id            INT NOT NULL AUTO_INCREMENT PRIMARY KEY,
    user_id       INT NOT NULL,
    flight_id     INT NOT NULL,
    snapshot_json JSON NOT NULL,
    reason        VARCHAR(255) NOT NULL DEFAULT '',
    source        VARCHAR(40) NOT NULL DEFAULT '',
    cancelled_at  DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    INDEX idx_cancelled_flights_flight (user_id, flight_id),
    CONSTRAINT fk_cancelled_flights_user FOREIGN KEY (user_id) REFERENCES users (id) ON DELETE RESTRICT
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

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
