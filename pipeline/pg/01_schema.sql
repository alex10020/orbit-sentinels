-- Orbital Sentinel -- integration database, PostgreSQL 16+ (version 2: several snapshots)
--
-- Changes from the SQLite version 1, following the A1 feedback:
--   * snapshots: one catalog download = one catalog_snapshot; every snapshot keeps its own rows
--   * normalisation: static object metadata in space_object, owner names in country,
--     each element set stored once (element_set) and referenced by snapshot_member
--   * declared foreign keys instead of post-hoc join checks (alerts -> objects of the
--     snapshot the engine screened, catalog -> country, boxscore -> country/snapshot)
--   * TIMESTAMPTZ / DATE instead of TEXT, JSONB for rejected records (no truncation)
--   * conjunction_alert partitioned by engine run; physical speed limit 22 km/s, and a
--     flag for alerts faster than the engine's screening assumption
-- Idempotent: safe to run again on an existing database.

CREATE TABLE IF NOT EXISTS ingestion_run (
    run_id         TEXT PRIMARY KEY,                    -- gp_20261209T170419123456Z
    source         TEXT NOT NULL CHECK (source IN ('gp','boxscore','alerts','cdm','engine_run')),
    file_name      TEXT NOT NULL,
    file_sha256    CHAR(64) NOT NULL,
    file_bytes     BIGINT NOT NULL CHECK (file_bytes >= 0),
    started_utc    TIMESTAMPTZ NOT NULL,
    finished_utc   TIMESTAMPTZ,
    rows_read      INTEGER NOT NULL DEFAULT 0,
    rows_loaded    INTEGER NOT NULL DEFAULT 0,
    rows_rejected  INTEGER NOT NULL DEFAULT 0,
    status         TEXT NOT NULL CHECK (status IN ('running','succeeded','failed','skipped')),
    error          TEXT
);
-- the same file can succeed only once: re-runs are skipped by the loader and refused here
CREATE UNIQUE INDEX IF NOT EXISTS ux_run_file_once ON ingestion_run (source, file_sha256) WHERE status = 'succeeded';

CREATE TABLE IF NOT EXISTS ingest_reject (
    reject_id      BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    run_id         TEXT NOT NULL REFERENCES ingestion_run(run_id),
    record_key     TEXT,
    reason         TEXT NOT NULL,
    raw_record     JSONB NOT NULL                       -- the whole original record
);

-- --------------------------------------------------------------------------
-- Reference data (generated in SQL)
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS country (
    spadoc_cd      TEXT PRIMARY KEY,                    -- Space-Track owner code
    country_name   TEXT                                  -- NULL: code used by the catalog but absent from the boxscore
);

CREATE TABLE IF NOT EXISTS object_type_dim (
    object_type     TEXT PRIMARY KEY,
    boxscore_bucket TEXT NOT NULL
);
INSERT INTO object_type_dim VALUES
  ('PAYLOAD','PAYLOAD'), ('ROCKET BODY','ROCKET BODY'), ('DEBRIS','DEBRIS'), ('UNKNOWN','TBA'), ('TBA','TBA')
ON CONFLICT DO NOTHING;

CREATE TABLE IF NOT EXISTS orbital_regime (
    regime          TEXT PRIMARY KEY,
    min_perigee_km  DOUBLE PRECISION NOT NULL,
    max_perigee_km  DOUBLE PRECISION,
    description     TEXT
);
INSERT INTO orbital_regime VALUES
  ('LEO',      0,     2000,  'Low Earth orbit: perigee above 0 and at most 2,000 km (screened by the engine)'),
  ('MEO/HEO',  2000,  35000, 'Medium or highly elliptical orbits'),
  ('GEO band', 35000, 36500, 'Geostationary belt'),
  ('BEYOND',   36500, NULL,  'Above GEO, lunar or escape trajectories')
ON CONFLICT DO NOTHING;

-- --------------------------------------------------------------------------
-- Source 1: Space-Track GP catalog
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS catalog_snapshot (
    snapshot_id     TEXT PRIMARY KEY CHECK (snapshot_id ~ '^\d{8}$'),   -- YYYYMMDD of the download
    snapshot_utc    TIMESTAMPTZ NOT NULL,                -- download time (manifest, else newest CREATION_DATE)
    records         INTEGER NOT NULL,
    ingestion_run_id TEXT NOT NULL UNIQUE REFERENCES ingestion_run(run_id)
);

-- Static metadata, one row per object; latest known values (names get assigned, types refined)
CREATE TABLE IF NOT EXISTS space_object (
    norad_cat_id     INTEGER PRIMARY KEY,
    object_id        TEXT,                               -- international designator YYYY-NNNP
    object_name      TEXT,
    object_type      TEXT NOT NULL REFERENCES object_type_dim(object_type),
    country_code     TEXT REFERENCES country(spadoc_cd),
    launch_date      DATE,
    site             TEXT,
    rcs_size         TEXT CHECK (rcs_size IN ('SMALL','MEDIUM','LARGE')),
    first_snapshot_id TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id),
    last_snapshot_id  TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id)
);
CREATE INDEX IF NOT EXISTS ix_object_country ON space_object(country_code);

-- One row per distinct element set (Space-Track GP_ID); shared by every snapshot that contains it
CREATE TABLE IF NOT EXISTS element_set (
    gp_id               BIGINT PRIMARY KEY,
    norad_cat_id        INTEGER NOT NULL REFERENCES space_object(norad_cat_id),
    epoch_utc           TIMESTAMPTZ NOT NULL,
    mean_motion_rev_day DOUBLE PRECISION NOT NULL CHECK (mean_motion_rev_day > 0),
    eccentricity        DOUBLE PRECISION NOT NULL CHECK (eccentricity >= 0 AND eccentricity < 1),
    inclination_deg     DOUBLE PRECISION NOT NULL CHECK (inclination_deg BETWEEN 0 AND 180),
    raan_deg            DOUBLE PRECISION NOT NULL CHECK (raan_deg >= 0 AND raan_deg < 360),
    arg_pericenter_deg  DOUBLE PRECISION NOT NULL CHECK (arg_pericenter_deg >= 0 AND arg_pericenter_deg < 360),
    mean_anomaly_deg    DOUBLE PRECISION NOT NULL CHECK (mean_anomaly_deg >= 0 AND mean_anomaly_deg < 360),
    bstar               DOUBLE PRECISION,
    mean_motion_dot     DOUBLE PRECISION,
    mean_motion_ddot    DOUBLE PRECISION,
    semimajor_axis_km   DOUBLE PRECISION,
    period_min          DOUBLE PRECISION,
    apoapsis_km         DOUBLE PRECISION,
    periapsis_km        DOUBLE PRECISION,
    rev_at_epoch        INTEGER,
    element_set_no      INTEGER,
    ephemeris_type      SMALLINT CHECK (ephemeris_type IN (0, 1)),
    classification_type CHAR(1),
    creation_date_utc   TIMESTAMPTZ,
    tle_line1           CHAR(69) NOT NULL,
    tle_line2           CHAR(69) NOT NULL,
    first_ingestion_run_id TEXT NOT NULL REFERENCES ingestion_run(run_id)
);
CREATE INDEX IF NOT EXISTS ix_elset_norad ON element_set(norad_cat_id);
CREATE INDEX IF NOT EXISTS ix_elset_epoch ON element_set(epoch_utc);

-- Which element set each object had in each snapshot (the composite key the feedback asked for)
CREATE TABLE IF NOT EXISTS snapshot_member (
    snapshot_id      TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id),
    norad_cat_id     INTEGER NOT NULL REFERENCES space_object(norad_cat_id),
    gp_id            BIGINT NOT NULL REFERENCES element_set(gp_id),
    decay_date       DATE,                               -- as reported in THIS snapshot (NULL = on orbit)
    ingestion_run_id TEXT NOT NULL REFERENCES ingestion_run(run_id),
    PRIMARY KEY (snapshot_id, norad_cat_id)
);
CREATE INDEX IF NOT EXISTS ix_member_gp ON snapshot_member(gp_id);

-- --------------------------------------------------------------------------
-- Source 2: boxscore (owner names moved to country: 2NF)
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS country_boxscore (
    snapshot_id                TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id),
    spadoc_cd                  TEXT NOT NULL REFERENCES country(spadoc_cd),
    orbital_tba                INTEGER NOT NULL CHECK (orbital_tba >= 0),
    orbital_payload_count      INTEGER NOT NULL CHECK (orbital_payload_count >= 0),
    orbital_rocket_body_count  INTEGER NOT NULL CHECK (orbital_rocket_body_count >= 0),
    orbital_debris_count       INTEGER NOT NULL CHECK (orbital_debris_count >= 0),
    orbital_total_count        INTEGER NOT NULL,
    decayed_payload_count      INTEGER NOT NULL CHECK (decayed_payload_count >= 0),
    decayed_rocket_body_count  INTEGER NOT NULL CHECK (decayed_rocket_body_count >= 0),
    decayed_debris_count       INTEGER NOT NULL CHECK (decayed_debris_count >= 0),
    decayed_total_count        INTEGER NOT NULL,
    country_total              INTEGER NOT NULL,
    ingestion_run_id           TEXT NOT NULL REFERENCES ingestion_run(run_id),
    PRIMARY KEY (snapshot_id, spadoc_cd),
    CHECK (orbital_total_count = orbital_tba + orbital_payload_count + orbital_rocket_body_count + orbital_debris_count),
    CHECK (decayed_total_count = decayed_payload_count + decayed_rocket_body_count + decayed_debris_count),
    CHECK (country_total = orbital_total_count + decayed_total_count)
);

-- --------------------------------------------------------------------------
-- Source 3: engine runs and their alerts
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS engine_run (
    engine_run_id        TEXT PRIMARY KEY CHECK (engine_run_id ~ '^\d{8}T\d{6}Z$'),
    snapshot_id          TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id),
    window_start_utc     TIMESTAMPTZ NOT NULL,
    window_hours         DOUBLE PRECISION NOT NULL CHECK (window_hours > 0),
    step_minutes         DOUBLE PRECISION NOT NULL CHECK (step_minutes > 0),
    threshold_km         DOUBLE PRECISION NOT NULL CHECK (threshold_km > 0),
    screening_speed_km_s DOUBLE PRECISION NOT NULL CHECK (screening_speed_km_s > 0),  -- sets the search radius
    screening_radius_km  DOUBLE PRECISION NOT NULL,
    max_epoch_age_days   DOUBLE PRECISION NOT NULL,
    objects_screened     INTEGER NOT NULL,              -- replaces the hand-typed 28,716 in check V7
    distinct_encounters  INTEGER NOT NULL,
    wall_clock_s         DOUBLE PRECISION,
    ingestion_run_id     TEXT NOT NULL REFERENCES ingestion_run(run_id),
    UNIQUE (engine_run_id, snapshot_id)                 -- target of the alerts' composite key
);

CREATE TABLE IF NOT EXISTS conjunction_alert (
    engine_run_id        TEXT NOT NULL,
    snapshot_id          TEXT NOT NULL,
    norad_1              INTEGER NOT NULL,
    norad_2              INTEGER NOT NULL,
    tca_utc              TIMESTAMPTZ NOT NULL,
    name_1 TEXT, name_2 TEXT, type_1 TEXT, type_2 TEXT,  -- as the engine saw them (kept on purpose)
    miss_distance_km     DOUBLE PRECISION NOT NULL CHECK (miss_distance_km >= 0),
    relative_speed_km_s  DOUBLE PRECISION NOT NULL CHECK (relative_speed_km_s >= 0 AND relative_speed_km_s <= 22),
    above_screening_speed BOOLEAN NOT NULL,             -- faster than the engine assumed: could have been missed
    altitude_km          DOUBLE PRECISION NOT NULL,
    x_km DOUBLE PRECISION, y_km DOUBLE PRECISION, z_km DOUBLE PRECISION,   -- TEME
    lat_deg              DOUBLE PRECISION CHECK (lat_deg BETWEEN -90 AND 90),     -- geodetic, WGS84
    lon_deg              DOUBLE PRECISION CHECK (lon_deg >= -180 AND lon_deg < 180),
    refined              BOOLEAN NOT NULL,
    ingestion_run_id     TEXT NOT NULL REFERENCES ingestion_run(run_id),
    PRIMARY KEY (engine_run_id, norad_1, norad_2),       -- one row per unordered pair per run
    CHECK (norad_1 < norad_2),                           -- canonical order makes (A,B) = (B,A)
    FOREIGN KEY (engine_run_id, snapshot_id) REFERENCES engine_run(engine_run_id, snapshot_id),
    -- both objects must belong to the snapshot the engine screened (was check V4)
    FOREIGN KEY (snapshot_id, norad_1) REFERENCES snapshot_member(snapshot_id, norad_cat_id),
    FOREIGN KEY (snapshot_id, norad_2) REFERENCES snapshot_member(snapshot_id, norad_cat_id)
) PARTITION BY LIST (engine_run_id);                     -- one partition per run, created by the loader
CREATE INDEX IF NOT EXISTS ix_alert_miss ON conjunction_alert(miss_distance_km);
CREATE INDEX IF NOT EXISTS ix_alert_tca  ON conjunction_alert(tca_utc);

-- Forecast time grid: generated in SQL for every engine run (generate_series)
CREATE TABLE IF NOT EXISTS forecast_time_grid (
    engine_run_id  TEXT NOT NULL REFERENCES engine_run(engine_run_id),
    step_index     INTEGER NOT NULL,
    t_utc          TIMESTAMPTZ NOT NULL,
    hour_of_run    INTEGER NOT NULL,
    PRIMARY KEY (engine_run_id, step_index)
);

-- --------------------------------------------------------------------------
-- Source 4: public CDMs
-- --------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cdm_public (
    cdm_id               BIGINT PRIMARY KEY,
    snapshot_id          TEXT NOT NULL REFERENCES catalog_snapshot(snapshot_id),  -- downloaded with this snapshot
    created_utc          TIMESTAMPTZ,
    tca_utc              TIMESTAMPTZ NOT NULL,
    min_rng_m            DOUBLE PRECISION NOT NULL CHECK (min_rng_m >= 0),        -- metres, as published
    pc                   DOUBLE PRECISION CHECK (pc BETWEEN 0 AND 1),
    sat_1_id             INTEGER NOT NULL,
    sat_1_name           TEXT,
    sat1_object_type     TEXT,
    sat1_rcs             TEXT,
    sat_2_id             INTEGER NOT NULL,
    sat_2_name           TEXT,
    sat2_object_type     TEXT,
    sat2_rcs             TEXT,
    emergency_reportable BOOLEAN,
    ingestion_run_id     TEXT NOT NULL REFERENCES ingestion_run(run_id)
    -- no FK to space_object: official messages are kept even if an object is missing from our catalog (check V9)
);
CREATE INDEX IF NOT EXISTS ix_cdm_tca ON cdm_public(tca_utc);
