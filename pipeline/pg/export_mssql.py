"""Export the PostgreSQL database (version 2) for SQL Server Management Studio (SSMS).

    python pipeline/pg/export_mssql.py --out pipeline/db/export_v2

Writes into --out:

  csv/<table>.csv                  one CSV per table (UTF-8, header row, empty field = NULL,
                                   times in UTC with a +00:00 offset, booleans as 1/0)
  orbital_sentinel_v2_mssql.sql    SQL Server script for SSMS: creates the database
                                   orbital_sentinel_v2 with the same keys, foreign keys and
                                   checks as PostgreSQL, loads the CSVs with BULK INSERT,
                                   generates the forecast time grid in SQL, rebuilds the views,
                                   and compares row counts, view counts and sums with the
                                   values PostgreSQL had at export time

PostgreSQL is only read, inside one read-only REPEATABLE READ transaction, so the CSVs and the
expected values all come from the same moment. Connection settings: the PG* variables in .env,
as for load.py. The script needs SQL Server 2017 or newer (BULK INSERT with FORMAT = 'CSV').
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
from datetime import date, datetime, timezone
from pathlib import Path

import psycopg
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SCRIPT_NAME = "orbital_sentinel_v2_mssql.sql"

# Load order (parents before children) and the column order of each table in PostgreSQL.
# BULK INSERT maps CSV fields by position, so these lists must match the CREATE TABLEs below;
# export() checks them against PostgreSQL's own column order before writing anything.
TABLES = {
    "ingestion_run": ["run_id", "source", "file_name", "file_sha256", "file_bytes", "started_utc",
                      "finished_utc", "rows_read", "rows_loaded", "rows_rejected", "status", "error"],
    "ingest_reject": ["reject_id", "run_id", "record_key", "reason", "raw_record"],
    "country": ["spadoc_cd", "country_name"],
    "object_type_dim": ["object_type", "boxscore_bucket"],
    "orbital_regime": ["regime", "min_perigee_km", "max_perigee_km", "description"],
    "catalog_snapshot": ["snapshot_id", "snapshot_utc", "records", "ingestion_run_id"],
    "space_object": ["norad_cat_id", "object_id", "object_name", "object_type", "country_code", "launch_date",
                     "site", "rcs_size", "first_snapshot_id", "last_snapshot_id"],
    "element_set": ["gp_id", "norad_cat_id", "epoch_utc", "mean_motion_rev_day", "eccentricity",
                    "inclination_deg", "raan_deg", "arg_pericenter_deg", "mean_anomaly_deg", "bstar",
                    "mean_motion_dot", "mean_motion_ddot", "semimajor_axis_km", "period_min", "apoapsis_km",
                    "periapsis_km", "rev_at_epoch", "element_set_no", "ephemeris_type", "classification_type",
                    "creation_date_utc", "tle_line1", "tle_line2", "first_ingestion_run_id"],
    "snapshot_member": ["snapshot_id", "norad_cat_id", "gp_id", "decay_date", "ingestion_run_id"],
    "country_boxscore": ["snapshot_id", "spadoc_cd", "orbital_tba", "orbital_payload_count",
                         "orbital_rocket_body_count", "orbital_debris_count", "orbital_total_count",
                         "decayed_payload_count", "decayed_rocket_body_count", "decayed_debris_count",
                         "decayed_total_count", "country_total", "ingestion_run_id"],
    "engine_run": ["engine_run_id", "snapshot_id", "window_start_utc", "window_hours", "step_minutes",
                   "threshold_km", "screening_speed_km_s", "screening_radius_km", "max_epoch_age_days",
                   "objects_screened", "distinct_encounters", "wall_clock_s", "ingestion_run_id"],
    "conjunction_alert": ["engine_run_id", "snapshot_id", "norad_1", "norad_2", "tca_utc", "name_1", "name_2",
                          "type_1", "type_2", "miss_distance_km", "relative_speed_km_s", "above_screening_speed",
                          "altitude_km", "x_km", "y_km", "z_km", "lat_deg", "lon_deg", "refined",
                          "ingestion_run_id"],
    "forecast_time_grid": ["engine_run_id", "step_index", "t_utc", "hour_of_run"],
    "cdm_public": ["cdm_id", "snapshot_id", "created_utc", "tca_utc", "min_rng_m", "pc", "sat_1_id", "sat_1_name",
                   "sat1_object_type", "sat1_rcs", "sat_2_id", "sat_2_name", "sat2_object_type", "sat2_rcs",
                   "emergency_reportable", "ingestion_run_id"],
    "pc_estimate": ["engine_run_id", "norad_1", "norad_2", "sigma_km", "hbr_m", "pc", "pc_max"],
}
# Primary keys, used only to write the CSV rows in a stable order.
ORDER_BY = {
    "ingestion_run": "run_id", "ingest_reject": "reject_id", "country": "spadoc_cd",
    "object_type_dim": "object_type", "orbital_regime": "regime", "catalog_snapshot": "snapshot_id",
    "space_object": "norad_cat_id", "element_set": "gp_id", "snapshot_member": "snapshot_id, norad_cat_id",
    "country_boxscore": "snapshot_id, spadoc_cd", "engine_run": "engine_run_id",
    "conjunction_alert": "engine_run_id, norad_1, norad_2", "forecast_time_grid": "engine_run_id, step_index",
    "cdm_public": "cdm_id", "pc_estimate": "engine_run_id, norad_1, norad_2, sigma_km",
}
# Generated in SQL Server from engine_run, like build_time_grid() in 02_generated.sql. Its CSV is
# still written, for tools other than SQL Server.
GENERATED = {"forecast_time_grid"}
# ingest_reject keeps its PostgreSQL identity values (BULK INSERT ... KEEPIDENTITY).
KEEP_IDENTITY = {"ingest_reject"}
VIEWS = ["v_snapshot_object", "v_screenable_object", "v_alert", "v_alert_pc", "v_cdm_encounter"]


# --------------------------------------------------------------------------- #
# SQL Server script. @@...@@ markers are filled in by write_script().
# --------------------------------------------------------------------------- #
HEADER = r"""/* Orbital Sentinel, integration database version 2, for SQL Server (SSMS).
   Generated by pipeline/pg/export_mssql.py from the PostgreSQL database on @@EXPORTED@@.

   How to use:
     1. Copy the csv folder that sits next to this script to a folder you can read, for
        example C:\orbital_sentinel_v2\csv\  (with Windows authentication BULK INSERT reads
        the files as your own Windows account).
     2. Set @csv_dir in the load section below to that folder (keep the trailing backslash).
     3. Run the whole script in SSMS (F5). It needs SQL Server 2017 or newer and took
        30 seconds on a laptop. It can be run again: it drops and rebuilds its own tables
        and views.
     4. The last two result sets compare the database with PostgreSQL at export time. Every
        line should read ok, and the final line ALL CHECKS PASSED.

   Differences from PostgreSQL, all forced by SQL Server:
     TIMESTAMPTZ -> DATETIMEOFFSET(6), stored in UTC (+00:00)
     TEXT -> NVARCHAR(n) for codes, names and keys; NVARCHAR(MAX) for free text
     JSONB -> NVARCHAR(MAX) with CHECK (ISJSON(...) = 1)
     BOOLEAN -> BIT;  regex CHECKs -> LIKE patterns;  LEAST/GREATEST -> CASE
     conjunction_alert is one table: SQL Server has no LIST partitioning, so the clustered
     primary key starts with engine_run_id and keeps the rows of each run together.
*/
SET NOCOUNT ON;
SET ANSI_NULLS ON;
SET QUOTED_IDENTIFIER ON;   -- needed for the filtered index; SSMS has it on, sqlcmd only with -I
GO

IF DB_ID('orbital_sentinel_v2') IS NULL CREATE DATABASE orbital_sentinel_v2;
GO
ALTER DATABASE orbital_sentinel_v2 SET RECOVERY SIMPLE;   -- the bulk load is minimally logged
GO
USE orbital_sentinel_v2;
GO
"""

SCHEMA = r"""
SET NOCOUNT ON;
SET XACT_ABORT ON;   -- any failed load stops the script instead of leaving half a database

DROP VIEW IF EXISTS dbo.v_alert_pc, dbo.v_cdm_encounter, dbo.v_alert, dbo.v_screenable_object,
                    dbo.v_snapshot_object;
DROP TABLE IF EXISTS dbo.pc_estimate, dbo.cdm_public, dbo.forecast_time_grid, dbo.conjunction_alert,
                     dbo.engine_run, dbo.country_boxscore, dbo.snapshot_member, dbo.element_set,
                     dbo.space_object, dbo.catalog_snapshot, dbo.orbital_regime, dbo.object_type_dim,
                     dbo.country, dbo.ingest_reject, dbo.ingestion_run;

CREATE TABLE dbo.ingestion_run (
    run_id         NVARCHAR(64)  NOT NULL PRIMARY KEY,
    source         NVARCHAR(16)  NOT NULL CHECK (source IN ('gp','boxscore','alerts','cdm','engine_run')),
    file_name      NVARCHAR(260) NOT NULL,
    file_sha256    CHAR(64)      NOT NULL,
    file_bytes     BIGINT        NOT NULL CHECK (file_bytes >= 0),
    started_utc    DATETIMEOFFSET(6) NOT NULL,
    finished_utc   DATETIMEOFFSET(6) NULL,
    rows_read      INT NOT NULL DEFAULT 0,
    rows_loaded    INT NOT NULL DEFAULT 0,
    rows_rejected  INT NOT NULL DEFAULT 0,
    status         NVARCHAR(16)  NOT NULL CHECK (status IN ('running','succeeded','failed','skipped')),
    error          NVARCHAR(MAX) NULL
);
-- the same file can succeed only once (a filtered unique index, like the partial index in PostgreSQL)
CREATE UNIQUE INDEX ux_run_file_once ON dbo.ingestion_run (source, file_sha256) WHERE status = 'succeeded';

CREATE TABLE dbo.ingest_reject (
    reject_id      BIGINT IDENTITY(1,1) NOT NULL PRIMARY KEY,
    run_id         NVARCHAR(64)  NOT NULL REFERENCES dbo.ingestion_run(run_id),
    record_key     NVARCHAR(64)  NULL,
    reason         NVARCHAR(MAX) NOT NULL,
    raw_record     NVARCHAR(MAX) NOT NULL CHECK (ISJSON(raw_record) = 1)   -- the whole original record
);

CREATE TABLE dbo.country (
    spadoc_cd      NVARCHAR(8)   NOT NULL PRIMARY KEY,
    country_name   NVARCHAR(128) NULL
);

CREATE TABLE dbo.object_type_dim (
    object_type     NVARCHAR(16) NOT NULL PRIMARY KEY,
    boxscore_bucket NVARCHAR(16) NOT NULL
);

CREATE TABLE dbo.orbital_regime (
    regime          NVARCHAR(16)  NOT NULL PRIMARY KEY,
    min_perigee_km  FLOAT NOT NULL,
    max_perigee_km  FLOAT NULL,
    description     NVARCHAR(MAX) NULL
);

CREATE TABLE dbo.catalog_snapshot (
    snapshot_id      NVARCHAR(8)  NOT NULL PRIMARY KEY CHECK (snapshot_id LIKE '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]'),
    snapshot_utc     DATETIMEOFFSET(6) NOT NULL,
    records          INT NOT NULL,
    ingestion_run_id NVARCHAR(64) NOT NULL UNIQUE REFERENCES dbo.ingestion_run(run_id)
);

CREATE TABLE dbo.space_object (
    norad_cat_id      INT          NOT NULL PRIMARY KEY,
    object_id         NVARCHAR(16) NULL,
    object_name       NVARCHAR(64) NULL,
    object_type       NVARCHAR(16) NOT NULL REFERENCES dbo.object_type_dim(object_type),
    country_code      NVARCHAR(8)  NULL REFERENCES dbo.country(spadoc_cd),
    launch_date       DATE         NULL,
    site              NVARCHAR(8)  NULL,
    rcs_size          NVARCHAR(8)  NULL CHECK (rcs_size IN ('SMALL','MEDIUM','LARGE')),
    first_snapshot_id NVARCHAR(8)  NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id),
    last_snapshot_id  NVARCHAR(8)  NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id)
);
CREATE INDEX ix_object_country ON dbo.space_object(country_code);

CREATE TABLE dbo.element_set (
    gp_id               BIGINT NOT NULL PRIMARY KEY,
    norad_cat_id        INT    NOT NULL REFERENCES dbo.space_object(norad_cat_id),
    epoch_utc           DATETIMEOFFSET(6) NOT NULL,
    mean_motion_rev_day FLOAT NOT NULL CHECK (mean_motion_rev_day > 0),
    eccentricity        FLOAT NOT NULL CHECK (eccentricity >= 0 AND eccentricity < 1),
    inclination_deg     FLOAT NOT NULL CHECK (inclination_deg BETWEEN 0 AND 180),
    raan_deg            FLOAT NOT NULL CHECK (raan_deg >= 0 AND raan_deg < 360),
    arg_pericenter_deg  FLOAT NOT NULL CHECK (arg_pericenter_deg >= 0 AND arg_pericenter_deg < 360),
    mean_anomaly_deg    FLOAT NOT NULL CHECK (mean_anomaly_deg >= 0 AND mean_anomaly_deg < 360),
    bstar               FLOAT NULL,
    mean_motion_dot     FLOAT NULL,
    mean_motion_ddot    FLOAT NULL,
    semimajor_axis_km   FLOAT NULL,
    period_min          FLOAT NULL,
    apoapsis_km         FLOAT NULL,
    periapsis_km        FLOAT NULL,
    rev_at_epoch        INT NULL,
    element_set_no      INT NULL,
    ephemeris_type      SMALLINT NULL CHECK (ephemeris_type IN (0, 1)),
    classification_type CHAR(1) NULL,
    creation_date_utc   DATETIMEOFFSET(6) NULL,
    tle_line1           CHAR(69) NOT NULL,
    tle_line2           CHAR(69) NOT NULL,
    first_ingestion_run_id NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id)
);
CREATE INDEX ix_elset_norad ON dbo.element_set(norad_cat_id);
CREATE INDEX ix_elset_epoch ON dbo.element_set(epoch_utc);

-- which element set each object had in each snapshot (composite key)
CREATE TABLE dbo.snapshot_member (
    snapshot_id      NVARCHAR(8)  NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id),
    norad_cat_id     INT          NOT NULL REFERENCES dbo.space_object(norad_cat_id),
    gp_id            BIGINT       NOT NULL REFERENCES dbo.element_set(gp_id),
    decay_date       DATE         NULL,
    ingestion_run_id NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id),
    PRIMARY KEY (snapshot_id, norad_cat_id)
);
CREATE INDEX ix_member_gp ON dbo.snapshot_member(gp_id);

CREATE TABLE dbo.country_boxscore (
    snapshot_id                NVARCHAR(8) NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id),
    spadoc_cd                  NVARCHAR(8) NOT NULL REFERENCES dbo.country(spadoc_cd),
    orbital_tba                INT NOT NULL CHECK (orbital_tba >= 0),
    orbital_payload_count      INT NOT NULL CHECK (orbital_payload_count >= 0),
    orbital_rocket_body_count  INT NOT NULL CHECK (orbital_rocket_body_count >= 0),
    orbital_debris_count       INT NOT NULL CHECK (orbital_debris_count >= 0),
    orbital_total_count        INT NOT NULL,
    decayed_payload_count      INT NOT NULL CHECK (decayed_payload_count >= 0),
    decayed_rocket_body_count  INT NOT NULL CHECK (decayed_rocket_body_count >= 0),
    decayed_debris_count       INT NOT NULL CHECK (decayed_debris_count >= 0),
    decayed_total_count        INT NOT NULL,
    country_total              INT NOT NULL,
    ingestion_run_id           NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id),
    PRIMARY KEY (snapshot_id, spadoc_cd),
    CHECK (orbital_total_count = orbital_tba + orbital_payload_count + orbital_rocket_body_count + orbital_debris_count),
    CHECK (decayed_total_count = decayed_payload_count + decayed_rocket_body_count + decayed_debris_count),
    CHECK (country_total = orbital_total_count + decayed_total_count)
);

CREATE TABLE dbo.engine_run (
    engine_run_id        NVARCHAR(16) NOT NULL PRIMARY KEY
                         CHECK (engine_run_id LIKE '[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z'),
    snapshot_id          NVARCHAR(8)  NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id),
    window_start_utc     DATETIMEOFFSET(6) NOT NULL,
    window_hours         FLOAT NOT NULL CHECK (window_hours > 0),
    step_minutes         FLOAT NOT NULL CHECK (step_minutes > 0),
    threshold_km         FLOAT NOT NULL CHECK (threshold_km > 0),
    screening_speed_km_s FLOAT NOT NULL CHECK (screening_speed_km_s > 0),
    screening_radius_km  FLOAT NOT NULL,
    max_epoch_age_days   FLOAT NOT NULL,
    objects_screened     INT NOT NULL,
    distinct_encounters  INT NOT NULL,
    wall_clock_s         FLOAT NULL,
    ingestion_run_id     NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id),
    CONSTRAINT uq_engine_run_snapshot UNIQUE (engine_run_id, snapshot_id)   -- target of the alerts' composite key
);

CREATE TABLE dbo.conjunction_alert (
    engine_run_id         NVARCHAR(16) NOT NULL,
    snapshot_id           NVARCHAR(8)  NOT NULL,
    norad_1               INT NOT NULL,
    norad_2               INT NOT NULL,
    tca_utc               DATETIMEOFFSET(6) NOT NULL,
    name_1 NVARCHAR(64) NULL, name_2 NVARCHAR(64) NULL, type_1 NVARCHAR(16) NULL, type_2 NVARCHAR(16) NULL,
    miss_distance_km      FLOAT NOT NULL CHECK (miss_distance_km >= 0),
    relative_speed_km_s   FLOAT NOT NULL CHECK (relative_speed_km_s >= 0 AND relative_speed_km_s <= 22),
    above_screening_speed BIT NOT NULL,
    altitude_km           FLOAT NOT NULL,
    x_km FLOAT NULL, y_km FLOAT NULL, z_km FLOAT NULL,                 -- TEME
    lat_deg               FLOAT NULL CHECK (lat_deg BETWEEN -90 AND 90),
    lon_deg               FLOAT NULL CHECK (lon_deg >= -180 AND lon_deg < 180),
    refined               BIT NOT NULL,
    ingestion_run_id      NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id),
    PRIMARY KEY (engine_run_id, norad_1, norad_2),       -- clustered: the rows of one run sit together
    CHECK (norad_1 < norad_2),
    FOREIGN KEY (engine_run_id, snapshot_id) REFERENCES dbo.engine_run(engine_run_id, snapshot_id),
    FOREIGN KEY (snapshot_id, norad_1) REFERENCES dbo.snapshot_member(snapshot_id, norad_cat_id),
    FOREIGN KEY (snapshot_id, norad_2) REFERENCES dbo.snapshot_member(snapshot_id, norad_cat_id)
);
CREATE INDEX ix_alert_miss ON dbo.conjunction_alert(miss_distance_km);
CREATE INDEX ix_alert_tca  ON dbo.conjunction_alert(tca_utc);

CREATE TABLE dbo.forecast_time_grid (
    engine_run_id  NVARCHAR(16) NOT NULL REFERENCES dbo.engine_run(engine_run_id),
    step_index     INT NOT NULL,
    t_utc          DATETIMEOFFSET(6) NOT NULL,
    hour_of_run    INT NOT NULL,
    PRIMARY KEY (engine_run_id, step_index)
);

CREATE TABLE dbo.cdm_public (
    cdm_id               BIGINT NOT NULL PRIMARY KEY,
    snapshot_id          NVARCHAR(8) NOT NULL REFERENCES dbo.catalog_snapshot(snapshot_id),
    created_utc          DATETIMEOFFSET(6) NULL,
    tca_utc              DATETIMEOFFSET(6) NOT NULL,
    min_rng_m            FLOAT NOT NULL CHECK (min_rng_m >= 0),     -- metres, as published
    pc                   FLOAT NULL CHECK (pc BETWEEN 0 AND 1),
    sat_1_id             INT NOT NULL,
    sat_1_name           NVARCHAR(64) NULL,
    sat1_object_type     NVARCHAR(16) NULL,
    sat1_rcs             NVARCHAR(8)  NULL,
    sat_2_id             INT NOT NULL,
    sat_2_name           NVARCHAR(64) NULL,
    sat2_object_type     NVARCHAR(16) NULL,
    sat2_rcs             NVARCHAR(8)  NULL,
    emergency_reportable BIT NULL,
    ingestion_run_id     NVARCHAR(64) NOT NULL REFERENCES dbo.ingestion_run(run_id)
    -- no FK to space_object: official messages are kept even if an object is missing from our catalog
);
CREATE INDEX ix_cdm_tca ON dbo.cdm_public(tca_utc);

CREATE TABLE dbo.pc_estimate (
    engine_run_id  NVARCHAR(16) NOT NULL,
    norad_1        INT NOT NULL,
    norad_2        INT NOT NULL,
    sigma_km       FLOAT NOT NULL CHECK (sigma_km > 0),          -- assumed 1-sigma position error per object, per axis
    hbr_m          FLOAT NOT NULL CHECK (hbr_m > 0),             -- combined hard-body radius
    pc             FLOAT NOT NULL CHECK (pc BETWEEN 0 AND 1),
    pc_max         FLOAT NOT NULL CHECK (pc_max BETWEEN 0 AND 1),
    PRIMARY KEY (engine_run_id, norad_1, norad_2, sigma_km),
    FOREIGN KEY (engine_run_id, norad_1, norad_2)
        REFERENCES dbo.conjunction_alert (engine_run_id, norad_1, norad_2) ON DELETE CASCADE
);
"""

LOAD_HEAD = r"""
/* Load the CSV files. CHECK_CONSTRAINTS makes SQL Server apply every CHECK and foreign key
   above to each row, and MAXERRORS = 0 stops the load at the first bad row. */
DECLARE @csv_dir NVARCHAR(400) = N'@@CSV_DIR@@';
DECLARE @sql NVARCHAR(MAX);
DECLARE @opts NVARCHAR(400) = N'FORMAT = ''CSV'', FIRSTROW = 2, FIELDQUOTE = ''"'', CODEPAGE = ''65001'', '
                            + N'ROWTERMINATOR = ''0x0a'', KEEPNULLS, CHECK_CONSTRAINTS, TABLOCK, MAXERRORS = 0';
"""

LOAD_ONE = r"""SET @sql = N'BULK INSERT dbo.@@T@@ FROM ''' + @csv_dir + N'@@T@@.csv'' WITH (' + @opts + N'@@EXTRA@@);';
EXEC sp_executesql @sql;
PRINT 'loaded @@T@@';
"""

TIME_GRID = r"""
/* Forecast time grid, generated in SQL from engine_run (build_time_grid() in PostgreSQL):
   one row per propagation step of each run. The numbers come from a cross join of a system view. */
WITH n AS (
    SELECT TOP (1000000) CAST(ROW_NUMBER() OVER (ORDER BY (SELECT NULL)) - 1 AS INT) AS i
    FROM sys.all_columns a CROSS JOIN sys.all_columns b)
INSERT INTO dbo.forecast_time_grid (engine_run_id, step_index, t_utc, hour_of_run)
SELECT r.engine_run_id, n.i,
       DATEADD(MILLISECOND, CAST(ROUND(n.i * r.step_minutes * 60000, 0) AS INT), r.window_start_utc),
       CAST(FLOOR(n.i * r.step_minutes / 60) AS INT)
FROM dbo.engine_run r
JOIN n ON n.i < CAST(ROUND(r.window_hours * 60 / r.step_minutes, 0) AS INT);
PRINT 'generated forecast_time_grid';
GO
"""

VIEWS_SQL = r"""
-- Every object of every snapshot, with the element set it had and its state at that snapshot.
CREATE VIEW dbo.v_snapshot_object AS
SELECT m.snapshot_id, s.snapshot_utc,
       o.norad_cat_id, o.object_id, o.object_name, o.object_type, o.country_code, o.rcs_size, o.launch_date,
       m.decay_date, CAST(CASE WHEN m.decay_date IS NULL THEN 1 ELSE 0 END AS BIT) AS on_orbit,
       e.gp_id, e.epoch_utc, e.periapsis_km, e.apoapsis_km, e.inclination_deg, e.eccentricity, e.period_min,
       e.bstar, e.ephemeris_type,
       DATEDIFF_BIG(MICROSECOND, e.epoch_utc, s.snapshot_utc) / 86400e6 AS epoch_age_days,
       r.regime
FROM dbo.snapshot_member m
JOIN dbo.catalog_snapshot s ON s.snapshot_id = m.snapshot_id
JOIN dbo.space_object o     ON o.norad_cat_id = m.norad_cat_id
JOIN dbo.element_set e      ON e.gp_id = m.gp_id
LEFT JOIN dbo.orbital_regime r
       ON e.periapsis_km > r.min_perigee_km
      AND (r.max_perigee_km IS NULL OR e.periapsis_km <= r.max_perigee_km);
GO

-- The engine's screening filter in SQL, per engine run.
CREATE VIEW dbo.v_screenable_object AS
SELECT r.engine_run_id, v.*,
       DATEDIFF_BIG(MICROSECOND, v.epoch_utc, r.window_start_utc) / 86400e6 AS epoch_age_at_run_days
FROM dbo.engine_run r
JOIN dbo.v_snapshot_object v ON v.snapshot_id = r.snapshot_id
WHERE v.on_orbit = 1
  AND v.regime = 'LEO'
  AND v.period_min < 225
  AND DATEDIFF_BIG(MICROSECOND, v.epoch_utc, r.window_start_utc) / 86400e6 <= r.max_epoch_age_days;
GO

-- Alerts with both owners attached.
CREATE VIEW dbo.v_alert AS
SELECT a.*, o1.country_code AS owner_1, o2.country_code AS owner_2
FROM dbo.conjunction_alert a
JOIN dbo.space_object o1 ON o1.norad_cat_id = a.norad_1
JOIN dbo.space_object o2 ON o2.norad_cat_id = a.norad_2;
GO

-- One row per alert with its Pc at the default sigma (1 km); alerts without a Pc keep NULLs.
CREATE VIEW dbo.v_alert_pc AS
SELECT a.*, o1.rcs_size AS rcs_size_1, o2.rcs_size AS rcs_size_2,
       p.sigma_km, p.hbr_m, p.pc, p.pc_max
FROM dbo.conjunction_alert a
JOIN dbo.space_object o1 ON o1.norad_cat_id = a.norad_1
JOIN dbo.space_object o2 ON o2.norad_cat_id = a.norad_2
LEFT JOIN dbo.pc_estimate p ON p.engine_run_id = a.engine_run_id AND p.norad_1 = a.norad_1
                           AND p.norad_2 = a.norad_2 AND p.sigma_km = 1.0;
GO

-- Public CDMs collapsed to encounters: mirrored copies (A,B)/(B,A) and successive updates of the
-- same event (TCAs within 30 minutes) become one row.
CREATE VIEW dbo.v_cdm_encounter AS
WITH c AS (
    SELECT snapshot_id,
           CASE WHEN sat_1_id < sat_2_id THEN sat_1_id ELSE sat_2_id END AS norad_1,
           CASE WHEN sat_1_id < sat_2_id THEN sat_2_id ELSE sat_1_id END AS norad_2,
           tca_utc, min_rng_m, pc, cdm_id
    FROM dbo.cdm_public),
s AS (
    SELECT c.*, LAG(tca_utc) OVER (PARTITION BY snapshot_id, norad_1, norad_2 ORDER BY tca_utc) AS prev_tca
    FROM c),
g AS (
    SELECT s.*, SUM(CASE WHEN prev_tca IS NULL OR DATEDIFF_BIG(SECOND, prev_tca, tca_utc) > 1800 THEN 1 ELSE 0 END)
                OVER (PARTITION BY snapshot_id, norad_1, norad_2 ORDER BY tca_utc) AS encounter_no
    FROM s)
SELECT snapshot_id, norad_1, norad_2, encounter_no,
       MIN(tca_utc) AS tca_utc, MIN(min_rng_m) AS min_rng_m, MAX(pc) AS max_pc, COUNT(*) AS messages
FROM g
GROUP BY snapshot_id, norad_1, norad_2, encounter_no;
GO
"""

CHECK_HEAD = r"""
/* Comparison with PostgreSQL at export time. Counts and times must match exactly; sums of
   floating-point columns may differ only in the last digits (relative tolerance 1e-9). */
SET NOCOUNT ON;
DECLARE @check TABLE (id INT IDENTITY PRIMARY KEY, check_name NVARCHAR(200), postgresql FLOAT,
                      sql_server FLOAT, tolerance FLOAT);
"""

CHECK_TAIL = r"""
SELECT check_name, postgresql, sql_server,
       CASE WHEN sql_server IS NOT NULL AND ABS(sql_server - postgresql) <= tolerance * ABS(postgresql)
            THEN 'ok' ELSE 'MISMATCH' END AS result
FROM @check ORDER BY id;

SELECT CASE WHEN COUNT(*) = 0 THEN 'ALL CHECKS PASSED'
            ELSE CONCAT(COUNT(*), ' CHECK(S) FAILED') END AS summary
FROM @check
WHERE NOT (sql_server IS NOT NULL AND ABS(sql_server - postgresql) <= tolerance * ABS(postgresql));
GO
"""


# --------------------------------------------------------------------------- #
def connect() -> psycopg.Connection:
    load_dotenv(ROOT / ".env")                         # PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE
    con = psycopg.connect(dbname=os.getenv("PGDATABASE", "orbital_sentinel"))
    # one consistent, read-only snapshot for every query of the export
    con.isolation_level = psycopg.IsolationLevel.REPEATABLE_READ
    con.read_only = True
    con.execute("SET TIME ZONE 'UTC'")
    return con


def fmt(v) -> str:
    """One CSV field in a form BULK INSERT converts without help."""
    if v is None:
        return ""                                           # empty field + KEEPNULLS = NULL
    if isinstance(v, bool):                                 # before int: bool is a subclass of int
        return "1" if v else "0"
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f") + " +00:00"
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, float):
        if not math.isfinite(v):
            raise ValueError(f"non-finite float {v!r}: SQL Server FLOAT cannot store it")
        return repr(v)                                      # shortest text that reads back to the same double
    if isinstance(v, (dict, list)):                         # JSONB
        return json.dumps(v, ensure_ascii=False)
    return str(v)


def check_columns(con: psycopg.Connection) -> None:
    for t, cols in TABLES.items():
        pg = [r[0] for r in con.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = 'public' AND table_name = %s ORDER BY ordinal_position", (t,))]
        if pg != cols:
            raise SystemExit(f"{t}: PostgreSQL columns {pg} differ from the export's {cols}; update export_mssql.py")


def export_csv(con: psycopg.Connection, out: Path) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    counts = {}
    for t, cols in TABLES.items():
        n = 0
        with open(out / f"{t}.csv", "w", newline="", encoding="utf-8") as f, \
                con.cursor(name=f"exp_{t}") as cur:        # server-side cursor: rows stream in batches
            w = csv.writer(f, lineterminator="\n")
            w.writerow(cols)
            cur.execute(f"SELECT {', '.join(cols)} FROM {t} ORDER BY {ORDER_BY[t]}")
            for row in cur:
                w.writerow([fmt(v) for v in row])
                n += 1
        counts[t] = n
        print(f"  {t:20s} {n:>9,} rows")
    return counts


def expected_values(con: psycopg.Connection, counts: dict) -> list[tuple[str, str, float, float]]:
    """(check name, SQL Server expression, PostgreSQL value, tolerance) for the comparison section."""
    checks = []
    for t, n in counts.items():
        checks.append((f"rows in {t}", f"(SELECT COUNT_BIG(*) FROM dbo.{t})", n, 0.0))
    for v in VIEWS:
        n = con.execute(f"SELECT count(*) FROM {v}").fetchone()[0]
        checks.append((f"rows in view {v}", f"(SELECT COUNT_BIG(*) FROM dbo.{v})", n, 0.0))
    n = con.execute("SELECT count(pc) FROM v_alert_pc").fetchone()[0]
    checks.append(("alerts with a Pc at sigma 1 km (v_alert_pc)",
                   "(SELECT COUNT_BIG(pc) FROM dbo.v_alert_pc)", n, 0.0))
    for run, n in con.execute("SELECT engine_run_id, count(*) FROM v_screenable_object GROUP BY 1 ORDER BY 1"):
        checks.append((f"screenable objects, run {run}",
                       f"(SELECT COUNT_BIG(*) FROM dbo.v_screenable_object WHERE engine_run_id = '{run}')", n, 0.0))
    for run, t0, t1 in con.execute(
            "SELECT engine_run_id, min(t_utc), max(t_utc) FROM forecast_time_grid GROUP BY 1 ORDER BY 1"):
        for label, agg, t in (("first", "MIN", t0), ("last", "MAX", t1)):
            checks.append((f"time grid {label} step, run {run} (difference in microseconds)",
                           f"(SELECT DATEDIFF_BIG(MICROSECOND, CAST('{fmt(t)}' AS DATETIMEOFFSET(6)), {agg}(t_utc)) "
                           f"FROM dbo.forecast_time_grid WHERE engine_run_id = '{run}')", 0, 0.0))
    for run, s in con.execute("SELECT engine_run_id, sum(miss_distance_km) FROM conjunction_alert GROUP BY 1 ORDER BY 1"):
        checks.append((f"sum of miss distances (km), run {run}",
                       f"(SELECT SUM(miss_distance_km) FROM dbo.conjunction_alert WHERE engine_run_id = '{run}')",
                       s, 1e-9))
    for run, s in con.execute("SELECT engine_run_id, sum(pc) FROM pc_estimate WHERE sigma_km = 1.0 GROUP BY 1 ORDER BY 1"):
        checks.append((f"summed Pc at sigma 1 km, run {run}",
                       f"(SELECT SUM(pc) FROM dbo.pc_estimate WHERE engine_run_id = '{run}' AND sigma_km = 1.0)",
                       s, 1e-9))
    return checks


def write_script(path: Path, csv_dir: str, checks: list, exported: str) -> None:
    parts = [HEADER.replace("@@EXPORTED@@", exported).lstrip(), SCHEMA,
             LOAD_HEAD.replace("@@CSV_DIR@@", csv_dir.replace("'", "''"))]
    for t in TABLES:
        if t in GENERATED:
            continue
        extra = ", KEEPIDENTITY" if t in KEEP_IDENTITY else ""
        parts.append(LOAD_ONE.replace("@@T@@", t).replace("@@EXTRA@@", extra))
    parts.append(TIME_GRID)
    parts.append(VIEWS_SQL)
    parts.append(CHECK_HEAD)
    for name, expr, pg_value, tol in checks:
        parts.append(f"INSERT INTO @check (check_name, postgresql, sql_server, tolerance) "
                     f"SELECT N'{name}', {pg_value!r}, {expr}, {tol!r};\n")
    parts.append(CHECK_TAIL)
    path.write_text("".join(parts), encoding="utf-8")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Export the PostgreSQL database for SQL Server (SSMS).")
    ap.add_argument("--out", type=Path, default=ROOT / "pipeline" / "db" / "export_v2")
    ap.add_argument("--csv-dir", default="C:\\orbital_sentinel_v2\\csv\\",
                    help="folder written into the script's @csv_dir (where the CSVs will be on the SQL Server side)")
    a = ap.parse_args(argv)
    if not a.csv_dir.endswith("\\"):
        a.csv_dir += "\\"
    with connect() as con:
        check_columns(con)
        print(f"writing {a.out / 'csv'}")
        counts = export_csv(con, a.out / "csv")
        checks = expected_values(con, counts)
    exported = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    write_script(a.out / SCRIPT_NAME, a.csv_dir, checks, exported)
    print(f"wrote {a.out / SCRIPT_NAME} ({len(checks)} checks)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
