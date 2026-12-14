# Data dictionary: Orbital Sentinel integration database

This dictionary describes the PostgreSQL integration database, which is version 2 of the pipeline. Its schema lives in
`pipeline/pg/01_schema.sql`, `02_generated.sql` and `04_pc.sql`. The SQLite database of
Assessment 1 (version 1, `pipeline/sql/`) is summarised in [section 8](#8-version-1-sqlite-differences).

All data on orbital objects comes from U.S. Space Command, via Space-Track.org.

## 1. Conventions

| Item | Convention |
|---|---|
| Times | `TIMESTAMPTZ`, stored in UTC. Column names end in `_utc`. |
| Dates | `DATE` (no time of day): launch and decay dates. |
| Distances | Kilometres (`_km`), except `cdm_public.min_rng_m`, which keeps the metres it is published in. |
| Speeds | Kilometres per second (`_km_s`). |
| Angles | Degrees (`_deg`). Angles in the orbital elements are folded into [0, 360). |
| Positions | `x_km`, `y_km`, `z_km` are in the TEME frame (True Equator, Mean Equinox), the native output frame of SGP4. `lat_deg` and `lon_deg` are geodetic on WGS84. |
| Object identity | `norad_cat_id` (NORAD catalog number) identifies one physical object in every table. |
| Pair identity | A conjunction pair is always stored with `norad_1 < norad_2`, so (A, B) and (B, A) are the same row. |
| Snapshot id | `YYYYMMDD` of the catalog download, for example `20261209`. |
| Engine run id | `YYYYMMDDTHHMMSSZ`, the UTC start time of the screening run, for example `20261209T170441Z`. |
| Ingestion run id | `<source>_<UTC timestamp>`, for example `gp_20261209T170419123456Z`. |
| Null | NULL means *not reported by the source*, unless a column note says otherwise (for example, a NULL `decay_date` means the object is on orbit). |

## 2. Sources

| # | Source | Format | Origin | Loaded into |
|---|---|---|---|---|
| 1 | GP catalog (general perturbations element sets) | JSON | Space-Track `class/gp` | `catalog_snapshot`, `space_object`, `element_set`, `snapshot_member` |
| 2 | Boxscore (objects per owner) | CSV | Space-Track `class/boxscore` | `country`, `country_boxscore` |
| 3 | Engine run summary and conjunction alerts | JSON / log + CSV | Our engine, `python main.py --full` | `engine_run`, `conjunction_alert` |
| 4 | Public conjunction data messages (CDMs) | JSON | Space-Track `class/cdm_public` | `cdm_public` |
| 5 | Generated in SQL | — | `01_schema.sql`, `02_generated.sql` | `object_type_dim`, `orbital_regime`, `forecast_time_grid`, views |
| 6 | Derived in Python | — | `pipeline/pg/pc.py` | `pc_estimate` |

Every source file is loaded once, identified by its SHA-256 hash, in a single transaction (`ingestion_run`).
Records that fail validation are not dropped: they are kept whole in `ingest_reject`.

## 3. Entity relationships

```
ingestion_run 1──* ingest_reject
ingestion_run 1──1 catalog_snapshot 1──* snapshot_member *──1 space_object *──1 country
                                         snapshot_member *──1 element_set   *──1 space_object
                                                                space_object *──1 object_type_dim
catalog_snapshot 1──* country_boxscore *──1 country
catalog_snapshot 1──* engine_run 1──* conjunction_alert ──> snapshot_member (both objects)
                       engine_run 1──* forecast_time_grid
                                       conjunction_alert 1──* pc_estimate
catalog_snapshot 1──* cdm_public          (no FK to space_object, by design: see 4.12)
```

## 4. Tables

Key: **PK** primary key, **FK** foreign key, **UQ** unique, **NN** not null.

### 4.1 `ingestion_run`: one row per attempt to load one source file

| Column | Type | Keys / null | Constraint | Description |
|---|---|---|---|---|
| run_id | TEXT | PK | | Load identifier, `<source>_<UTC timestamp>`. |
| source | TEXT | NN | `gp`, `boxscore`, `alerts`, `cdm`, `engine_run` | Which source the file belongs to. |
| file_name | TEXT | NN | | File name in the landing zone. |
| file_sha256 | CHAR(64) | NN | | SHA-256 of the file. A succeeded `(source, file_sha256)` pair is unique, so a file can load only once. |
| file_bytes | BIGINT | NN | ≥ 0 | File size. |
| started_utc | TIMESTAMPTZ | NN | | Load start. |
| finished_utc | TIMESTAMPTZ | | | Load end; NULL while running. |
| rows_read | INTEGER | NN | default 0 | Records read from the file. |
| rows_loaded | INTEGER | NN | default 0 | Records written to the target tables. |
| rows_rejected | INTEGER | NN | default 0 | Records written to `ingest_reject`. Check V1 requires `rows_read = rows_loaded + rows_rejected`. |
| status | TEXT | NN | `running`, `succeeded`, `failed`, `skipped` | Outcome. `skipped` means the hash was already loaded. |
| error | TEXT | | | Error message when `status = 'failed'`. |

### 4.2 `ingest_reject`: records that failed validation

| Column | Type | Keys / null | Description |
|---|---|---|---|
| reject_id | BIGINT | PK, identity | Surrogate key. |
| run_id | TEXT | FK → `ingestion_run`, NN | Load that rejected the record. |
| record_key | TEXT | | Source key of the record if it could be read (GP_ID, CDM_ID, SPADOC_CD). |
| reason | TEXT | NN | Why it was rejected, for example `PC outside [0, 1]`. |
| raw_record | JSONB | NN | The whole original record, untruncated. |

### 4.3 `country`: owner codes (reference data)

| Column | Type | Keys / null | Source field | Description |
|---|---|---|---|---|
| spadoc_cd | TEXT | PK | boxscore `SPADOC_CD`, GP `COUNTRY_CODE` | Space-Track owner code, for example `US`, `PRC`, `CIS`. |
| country_name | TEXT | | boxscore `COUNTRY` | Owner name. NULL when the catalog uses a code that is absent from the boxscore. |

### 4.4 `object_type_dim`: object types (generated in SQL)

| Column | Type | Keys / null | Description |
|---|---|---|---|
| object_type | TEXT | PK | Type as the GP catalog spells it: `PAYLOAD`, `ROCKET BODY`, `DEBRIS`, `UNKNOWN`, `TBA`. |
| boxscore_bucket | TEXT | NN | Boxscore column the type is counted in. `UNKNOWN` and `TBA` both map to `TBA`. |

### 4.5 `orbital_regime`: orbit classes by perigee (generated in SQL)

| Column | Type | Keys / null | Description |
|---|---|---|---|
| regime | TEXT | PK | `LEO`, `MEO/HEO`, `GEO band`, `BEYOND`. |
| min_perigee_km | DOUBLE PRECISION | NN | Lower bound, exclusive. |
| max_perigee_km | DOUBLE PRECISION | | Upper bound, inclusive; NULL means no upper bound. |
| description | TEXT | | Plain-language definition. |

Rows: LEO (0, 2,000], MEO/HEO (2,000, 35,000], GEO band (35,000, 36,500], BEYOND > 36,500 km.
Regimes are assigned on **perigee**, so eccentric orbits that dip into LEO count as LEO.

### 4.6 `catalog_snapshot`: one row per GP catalog download

| Column | Type | Keys / null | Constraint | Description |
|---|---|---|---|---|
| snapshot_id | TEXT | PK | matches `^\d{8}$` | Download date, `YYYYMMDD`. |
| snapshot_utc | TIMESTAMPTZ | NN | | Download time, from the landing-zone manifest, or else the newest `CREATION_DATE` in the file. |
| records | INTEGER | NN | | Element sets in the file. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, UQ, NN | | Load that created the snapshot. |

### 4.7 `space_object`: static metadata, one row per physical object

Holds the latest known values: objects receive names and their types get refined as later snapshots arrive.

| Column | Type | Keys / null | Constraint | Source field (GP) | Description |
|---|---|---|---|---|---|
| norad_cat_id | INTEGER | PK | | `NORAD_CAT_ID` | NORAD catalog number. |
| object_id | TEXT | | | `OBJECT_ID` | International designator, `YYYY-NNNP` (launch year, launch number, piece). |
| object_name | TEXT | | | `OBJECT_NAME` | Common name, for example `STARLINK-31167`, `CZ-6A DEB`. |
| object_type | TEXT | FK → `object_type_dim`, NN | | `OBJECT_TYPE` | Payload, rocket body, debris or unknown. |
| country_code | TEXT | FK → `country` | | `COUNTRY_CODE` | Owner code. Indexed. |
| launch_date | DATE | | | `LAUNCH_DATE` | Launch date. |
| site | TEXT | | | `SITE` | Launch site code. |
| rcs_size | TEXT | | `SMALL`, `MEDIUM`, `LARGE` | `RCS_SIZE` | Radar cross-section class (< 0.1 m², 0.1–1 m², > 1 m²). It sets the hard-body radius used for Pc. |
| first_snapshot_id | TEXT | FK → `catalog_snapshot`, NN | | — | First snapshot the object appeared in. |
| last_snapshot_id | TEXT | FK → `catalog_snapshot`, NN | | — | Latest snapshot the object appeared in. |

### 4.8 `element_set`: one row per distinct element set

An element set that has not changed between downloads is stored once and shared by both snapshots.

| Column | Type | Keys / null | Constraint | Source field (GP) | Description |
|---|---|---|---|---|---|
| gp_id | BIGINT | PK | | `GP_ID` | Space-Track id of this element set. |
| norad_cat_id | INTEGER | FK → `space_object`, NN | | `NORAD_CAT_ID` | Object the elements describe. Indexed. |
| epoch_utc | TIMESTAMPTZ | NN | | `EPOCH` | Reference time of the elements. Indexed. |
| mean_motion_rev_day | DOUBLE PRECISION | NN | > 0 | `MEAN_MOTION` | Revolutions per day. |
| eccentricity | DOUBLE PRECISION | NN | [0, 1) | `ECCENTRICITY` | Orbit shape; 0 is circular. |
| inclination_deg | DOUBLE PRECISION | NN | [0, 180] | `INCLINATION` | Angle between the orbit plane and the equator. |
| raan_deg | DOUBLE PRECISION | NN | [0, 360) | `RA_OF_ASC_NODE` | Right ascension of the ascending node. |
| arg_pericenter_deg | DOUBLE PRECISION | NN | [0, 360) | `ARG_OF_PERICENTER` | Argument of perigee. |
| mean_anomaly_deg | DOUBLE PRECISION | NN | [0, 360) | `MEAN_ANOMALY` | Position along the orbit at epoch. |
| bstar | DOUBLE PRECISION | | | `BSTAR` | SGP4 drag term (1/Earth radii). |
| mean_motion_dot | DOUBLE PRECISION | | | `MEAN_MOTION_DOT` | First derivative of mean motion ÷ 2 (rev/day²). |
| mean_motion_ddot | DOUBLE PRECISION | | | `MEAN_MOTION_DDOT` | Second derivative of mean motion ÷ 6 (rev/day³). |
| semimajor_axis_km | DOUBLE PRECISION | | | `SEMIMAJOR_AXIS` | Semi-major axis. |
| period_min | DOUBLE PRECISION | | | `PERIOD` | Orbital period in minutes. ≥ 225 min marks a deep-space orbit, which the engine excludes. |
| apoapsis_km | DOUBLE PRECISION | | | `APOAPSIS` | Apogee altitude above the Earth's surface. |
| periapsis_km | DOUBLE PRECISION | | | `PERIAPSIS` | Perigee altitude above the Earth's surface; sets the regime. |
| rev_at_epoch | INTEGER | | | `REV_AT_EPOCH` | Revolution count at epoch. |
| element_set_no | INTEGER | | | `ELEMENT_SET_NO` | Element set number. |
| ephemeris_type | SMALLINT | | 0 or 1 | `EPHEMERIS_TYPE` | Ephemeris type; 0 is SGP4. |
| classification_type | CHAR(1) | | | `CLASSIFICATION_TYPE` | `U` for unclassified. |
| creation_date_utc | TIMESTAMPTZ | | | `CREATION_DATE` | When Space-Track created the record. |
| tle_line1 | CHAR(69) | NN | | `TLE_LINE1` | Two-line element set, line 1, as fed to SGP4. |
| tle_line2 | CHAR(69) | NN | | `TLE_LINE2` | Two-line element set, line 2. |
| first_ingestion_run_id | TEXT | FK → `ingestion_run`, NN | | — | Load that first stored this element set. |

### 4.9 `snapshot_member`: which element set each object had in each snapshot

| Column | Type | Keys / null | Source field (GP) | Description |
|---|---|---|---|---|
| snapshot_id | TEXT | PK (1/2), FK → `catalog_snapshot` | — | Snapshot. |
| norad_cat_id | INTEGER | PK (2/2), FK → `space_object` | `NORAD_CAT_ID` | Object. |
| gp_id | BIGINT | FK → `element_set`, NN | `GP_ID` | Element set the object had in this snapshot. Indexed. |
| decay_date | DATE | | `DECAY_DATE` | Re-entry date as reported **in this snapshot**; NULL means on orbit. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, NN | — | Load that wrote the row. |

### 4.10 `country_boxscore`: object counts per owner per snapshot

| Column | Type | Keys / null | Source field (boxscore) | Description |
|---|---|---|---|---|
| snapshot_id | TEXT | PK (1/2), FK → `catalog_snapshot` | — | Snapshot the boxscore was downloaded with. |
| spadoc_cd | TEXT | PK (2/2), FK → `country` | `SPADOC_CD` | Owner code. The `ALL` grand-total row is set aside to `ingest_reject` and used only for reconciliation. |
| orbital_tba | INTEGER | NN, ≥ 0 | `ORBITAL_TBA` | On orbit, type to be assigned. |
| orbital_payload_count | INTEGER | NN, ≥ 0 | `ORBITAL_PAYLOAD_COUNT` | Payloads on orbit. |
| orbital_rocket_body_count | INTEGER | NN, ≥ 0 | `ORBITAL_ROCKET_BODY_COUNT` | Rocket bodies on orbit. |
| orbital_debris_count | INTEGER | NN, ≥ 0 | `ORBITAL_DEBRIS_COUNT` | Debris on orbit. |
| orbital_total_count | INTEGER | NN | `ORBITAL_TOTAL_COUNT` | Must equal the sum of the four orbital columns. |
| decayed_payload_count | INTEGER | NN, ≥ 0 | `DECAYED_PAYLOAD_COUNT` | Payloads re-entered. |
| decayed_rocket_body_count | INTEGER | NN, ≥ 0 | `DECAYED_ROCKET_BODY_COUNT` | Rocket bodies re-entered. |
| decayed_debris_count | INTEGER | NN, ≥ 0 | `DECAYED_DEBRIS_COUNT` | Debris re-entered. |
| decayed_total_count | INTEGER | NN | `DECAYED_TOTAL_COUNT` | Must equal the sum of the three decayed columns. |
| country_total | INTEGER | NN | `COUNTRY_TOTAL` | Must equal orbital total + decayed total. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, NN | — | Load that wrote the row. |

### 4.11 `engine_run`: one row per screening run of the engine

Loaded from `logs/run_summary_<run>.json`, or parsed from the run log when the summary is missing.

| Column | Type | Keys / null | Constraint | Description |
|---|---|---|---|---|
| engine_run_id | TEXT | PK | matches `^\d{8}T\d{6}Z$` | Run id. |
| snapshot_id | TEXT | FK → `catalog_snapshot`, NN | | Catalog snapshot the run screened. `(engine_run_id, snapshot_id)` is unique, and the alerts reference it. |
| window_start_utc | TIMESTAMPTZ | NN | | Start of the forecast window. |
| window_hours | DOUBLE PRECISION | NN | > 0 | Forecast length; 72 for a full run. |
| step_minutes | DOUBLE PRECISION | NN | > 0 | Propagation time step. |
| threshold_km | DOUBLE PRECISION | NN | > 0 | Miss-distance screening threshold; default 5 km. |
| screening_speed_km_s | DOUBLE PRECISION | NN | > 0 | Highest closing speed the coarse search is sized for; default 19 km/s. |
| screening_radius_km | DOUBLE PRECISION | NN | | Coarse search radius = threshold + speed × step / 2. |
| max_epoch_age_days | DOUBLE PRECISION | NN | | Element sets older than this at window start are excluded; default 14. |
| objects_screened | INTEGER | NN | | Objects the engine propagated. |
| distinct_encounters | INTEGER | NN | | Distinct encounters the engine reported. Check V8 compares it with the loaded alert count. |
| wall_clock_s | DOUBLE PRECISION | | | Run time in seconds. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, NN | | Load that wrote the row. |

### 4.12 `conjunction_alert`: predicted close approaches, one row per pair per run

Partitioned by `engine_run_id`, one partition per run. Loaded from `conjunction_alerts_<run>.csv`.

| Column | Type | Keys / null | Constraint | Source column (CSV) | Description |
|---|---|---|---|---|---|
| engine_run_id | TEXT | PK (1/3), FK → `engine_run` | | — | Run that predicted the encounter. |
| snapshot_id | TEXT | NN, FK → `engine_run`, `snapshot_member` | | — | Snapshot screened. Both objects must be members of it. |
| norad_1 | INTEGER | PK (2/3), NN | `norad_1 < norad_2` | `norad_1` | Lower NORAD number of the pair. |
| norad_2 | INTEGER | PK (3/3), NN | | `norad_2` | Higher NORAD number of the pair. |
| tca_utc | TIMESTAMPTZ | NN | | `tca_utc` | Time of closest approach. Indexed. |
| name_1, name_2 | TEXT | | | `name_1`, `name_2` | Object names as the engine saw them, kept on purpose because names change between snapshots. |
| type_1, type_2 | TEXT | | | `type_1`, `type_2` | Object types as the engine saw them. |
| miss_distance_km | DOUBLE PRECISION | NN | ≥ 0 | `miss_distance_km` | Separation at TCA. Indexed. |
| relative_speed_km_s | DOUBLE PRECISION | NN | [0, 22] | `relative_speed_km_s` | Closing speed at TCA. 22 km/s is the physical ceiling for two objects in LEO. |
| above_screening_speed | BOOLEAN | NN | | derived | TRUE when faster than the run's `screening_speed_km_s`, meaning similar encounters could have been missed (check V10). |
| altitude_km | DOUBLE PRECISION | NN | | `altitude_km` | Altitude of the encounter. |
| x_km, y_km, z_km | DOUBLE PRECISION | | | `x_km`, `y_km`, `z_km` | Encounter position, TEME frame. |
| lat_deg | DOUBLE PRECISION | | [-90, 90] | derived | Geodetic latitude, WGS84. |
| lon_deg | DOUBLE PRECISION | | [-180, 180) | derived | Longitude, WGS84. |
| refined | BOOLEAN | NN | | `refined` | TRUE when the TCA was refined by golden-section search on the true SGP4 separation (to 0.05 s); FALSE when it is the linear-motion estimate. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, NN | | — | Load that wrote the row. |

### 4.13 `forecast_time_grid`: propagation time steps (generated in SQL)

Built per run by `build_time_grid(run_id)` with `generate_series`.

| Column | Type | Keys / null | Description |
|---|---|---|---|
| engine_run_id | TEXT | PK (1/2), FK → `engine_run` | Run. |
| step_index | INTEGER | PK (2/2) | Step number, 0 to window_hours × 60 / step_minutes − 1. |
| t_utc | TIMESTAMPTZ | NN | window_start_utc + step_index × step_minutes. |
| hour_of_run | INTEGER | NN | Whole hours since the window start, for hourly grouping. |

### 4.14 `cdm_public`: official public conjunction data messages

Kept for validation, so that our predictions can be compared with official ones. There is deliberately no FK to `space_object`:
official messages are kept even when an object is missing from our catalog.

| Column | Type | Keys / null | Constraint | Source field (CDM) | Description |
|---|---|---|---|---|---|
| cdm_id | BIGINT | PK | | `CDM_ID` | Message id. |
| snapshot_id | TEXT | FK → `catalog_snapshot`, NN | | — | Snapshot the messages were downloaded with. |
| created_utc | TIMESTAMPTZ | | | `CREATED` | When the message was issued. |
| tca_utc | TIMESTAMPTZ | NN | | `TCA` | Time of closest approach. Indexed. |
| min_rng_m | DOUBLE PRECISION | NN | ≥ 0 | `MIN_RNG` | Miss distance, **metres**, as published. |
| pc | DOUBLE PRECISION | | [0, 1] | `PC` | Official probability of collision. |
| sat_1_id, sat_2_id | INTEGER | NN | | `SAT_1_ID`, `SAT_2_ID` | NORAD numbers of the two objects, in published order. |
| sat_1_name, sat_2_name | TEXT | | | `SAT_1_NAME`, `SAT_2_NAME` | Object names. |
| sat1_object_type, sat2_object_type | TEXT | | | `SAT1_OBJECT_TYPE`, `SAT2_OBJECT_TYPE` | Object types. |
| sat1_rcs, sat2_rcs | TEXT | | | `SAT1_RCS`, `SAT2_RCS` | Radar cross-section classes. |
| emergency_reportable | BOOLEAN | | | `EMERGENCY_REPORTABLE` (`Y`/`N`) | Flagged as emergency-reportable. |
| ingestion_run_id | TEXT | FK → `ingestion_run`, NN | | — | Load that wrote the row. |

### 4.15 `pc_estimate`: probability of collision per alert (derived, `pc.py`)

Public element sets carry no covariance, so every Pc here is computed under an **assumed** position error.

| Column | Type | Keys / null | Constraint | Description |
|---|---|---|---|---|
| engine_run_id | TEXT | PK (1/4), FK → `conjunction_alert` | | Run. |
| norad_1 | INTEGER | PK (2/4), FK → `conjunction_alert` | | Lower NORAD number. |
| norad_2 | INTEGER | PK (3/4), FK → `conjunction_alert` | | Higher NORAD number. |
| sigma_km | DOUBLE PRECISION | PK (4/4) | > 0 | Assumed 1-σ position error per object, per axis. 1 km for every alert, plus 0.2, 0.5 and 2 km for alerts under 1 km and for alerts matching a CDM. |
| hbr_m | DOUBLE PRECISION | NN | > 0 | Combined hard-body radius (r1 + r2), from the RCS classes. |
| pc | DOUBLE PRECISION | NN | [0, 1] | 2D probability of collision at this σ. |
| pc_max | DOUBLE PRECISION | NN | [0, 1] | Highest Pc that any isotropic σ could give; an upper bound that does not depend on σ. |

Rows are deleted with their alert (`ON DELETE CASCADE`).

## 5. Views

| View | Grain | What it adds |
|---|---|---|
| `v_snapshot_object` | snapshot × object | Object metadata, its element set in that snapshot, `on_orbit` (`decay_date IS NULL`), `epoch_age_days` (snapshot time − epoch), and its `regime`. |
| `v_screenable_object` | engine run × object | The engine's screening filter rewritten in SQL: on orbit, LEO perigee, period < 225 min, element set no older than `max_epoch_age_days` at window start. Adds `epoch_age_at_run_days`. Check V7 compares its count with `engine_run.objects_screened`. |
| `v_alert` | alert | Alerts with both owners' country codes (`owner_1`, `owner_2`). |
| `v_alert_pc` | alert | Alerts with both RCS classes and the Pc at σ = 1 km. NULL Pc means not computed yet. |
| `v_cdm_encounter` | snapshot × pair × encounter | Public CDMs collapsed to encounters: mirrored pairs merged, and updates of one event (TCAs within 30 min) merged. Gives `min_rng_m`, `max_pc` and the number of `messages`. |

## 6. Validation checks

`pipeline/pg/03_validation.sql`, run by `python pipeline/pg/validate.py`. A FAIL sets a non-zero exit code.

| Check | What it enforces |
|---|---|
| V1 | Every file: rows read = rows loaded + rows rejected, and the loaded rows are in the table. |
| V2 | Every file that failed to load was loaded later. |
| V3 | Every snapshot has its catalog and boxscore; every engine run has its alerts. |
| V4 | Each snapshot member points to an element set of the same object. |
| V5 | On-orbit objects per snapshot: catalog against boxscore. |
| V6 | Objects reported decayed in one snapshot and on orbit in a later one. |
| V7 | Objects screened by the engine against the SQL screening filter. |
| V8 | Loaded alerts per run = the engine's distinct-encounter count. |
| V9 | Alerts stay inside their run's limits (miss ≤ threshold, TCA inside the window). |
| V10 | Alerts faster than the run's screening speed. |
| V11 | The generated time grid has one row per propagation step. |
| V12 | Recall against public CDMs: in-scope CDM encounters the engine also flagged. |
| V13 | Alerts that involve an object already reported as decayed. |
| V14 | Every alert has a Pc at σ = 1 km; pc and pc_max lie in [0, 1], with pc ≤ pc_max. |

Q1–Q7 in the same file are example downstream queries (snapshot comparison, runs side by side, closest approaches,
encounters by owner pair, hourly load, Pc against CDMs).

## 7. Raw document store (MongoDB)

`pipeline/mongo/load_raw.py` keeps every source record exactly as Space-Track published it, alongside the relational model.
Database `orbital_sentinel_raw` by default.

| Collection | `_id` | Content |
|---|---|---|
| `raw_file` | SHA-256 of the file | One document per landing-zone file: name, source, snapshot, bytes, download time, records. A hash already here is never loaded again. |
| `gp_raw` | `GP_ID` | The whole original GP record, plus the snapshots it appeared in. |
| `gp_conflict` | — | A `GP_ID` re-published with different content: kept, never overwritten. |
| `cdm_raw` | `CDM_ID` | The whole CDM record. |
| `boxscore_raw` | `<snapshot>:<SPADOC_CD>` | One owner row per snapshot. |
| `engine_raw` | engine run id | Run summary (JSON) or log (text). |

## 8. Version 1 (SQLite) differences

Assessment 1 used a single SQLite database (`pipeline/sql/01_schema.sql`). Version 2 replaces it as follows:

| Version 1 (SQLite) | Version 2 (PostgreSQL) |
|---|---|
| One catalog download only | Several snapshots (`catalog_snapshot`) |
| `gp_element_set`: object metadata, elements and decay date in one wide table | Split into `space_object`, `element_set` and `snapshot_member` |
| Owner name repeated in `country_boxscore.country` | Moved to `country` (second normal form) |
| Dates and times stored as TEXT | `DATE` and `TIMESTAMPTZ` |
| Rejected records truncated at 4,000 characters | `JSONB`, untruncated |
| Referential integrity checked after loading by join queries | Declared foreign keys |
| Single `conjunction_alert` table | Partitioned by engine run; speed ceiling of 22 km/s; `above_screening_speed` flag |
| — | `pc_estimate`, `v_alert_pc` |
