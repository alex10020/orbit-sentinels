# Ingestion pipeline

## PostgreSQL v2 quick start

Assessment 2 uses PostgreSQL for the 31 October and 9 December 2026 snapshots.
MongoDB stores the original Space-Track records. The December run produced 160,862
alerts from 28,810 screened objects.

Run these commands from the repository root with PostgreSQL available, the PG settings
from `.env.example` configured in `.env`, and authorized source files in `pipeline/data/raw/`.

```bash
pip install -r pipeline/pg/requirements.txt
python pipeline/pg/load.py --landing pipeline/data/raw
python pipeline/pg/pc.py
python pipeline/pg/validate.py
```

For SSMS, run `python pipeline/pg/export_mssql.py`. It writes CSVs and a SQL Server
script to `pipeline/db/export_v2/`. Create a native backup separately in SQL Server
after loading and checking the database.

[PostgreSQL details](#postgresql-version-several-snapshots) · [MongoDB](#raw-store-mongodb) · [Daily job](#daily-job)



### PostgreSQL version (several snapshots)

See the [data dictionary](DATA_DICTIONARY.md) for tables, columns, views and validation checks.

`pipeline/pg/` keeps every catalog download as its own snapshot (31 Oct and 9 Dec so far)
in one PostgreSQL database. Connection settings come from the `PG*` lines in `.env`
(see `.env.example`).

```
pip install -r pipeline/pg/requirements.txt
python pipeline/pg/load.py --landing pipeline/data/raw     # creates the database if needed, loads every file
python pipeline/pg/pc.py                                   # collision probability for every run's alerts
python pipeline/pg/validate.py                             # exit code 1 if a check fails
```

The loader reads file names from the landing zone: `gp_catalog_YYYYMMDD.json`,
`boxscore_YYYYMMDD.csv`, `cdm_public_YYYYMMDDTHHMMSSZ.json`,
`engine_run_<RUN>.json` (the run summary from `logs/`) or `engine_run_<RUN>.log`,
and `conjunction_alerts_<RUN>.csv`. Each file loads once (SHA256), in one transaction.

**Collision probability.** `pc.py` fills `pc_estimate` (schema in `04_pc.sql`)
with a 2D Pc for every alert. Public element sets carry no covariance, so the
position error is assumed: σ = 1 km per object for every alert, plus 0.2, 0.5
and 2 km for alerts under 1 km and for alerts that match a public CDM. The
hard-body radius comes from each object's radar cross-section class. `pc_max`
is the highest Pc any isotropic σ could give. Check V14 fails for a run that
`pc.py` has not scored yet. Queries Q6 and Q7 compare the result with the
public CDMs. For the 9 December run, no σ reproduces the CDM values: 20 of
the 23 matched CDM PCs are above our `pc_max`, and the rankings do not agree.
The method, assumptions and references are in the docstring of `pc.py`.

**Opening it in SSMS.** SSMS cannot open PostgreSQL, so `export_mssql.py`
exports the database for SQL Server. It only reads PostgreSQL.

```
python pipeline/pg/export_mssql.py      # writes pipeline/db/export_v2/
```

It writes one CSV per table and `orbital_sentinel_v2_mssql.sql`. Copy the `csv`
folder to a place your Windows account can read, set `@csv_dir` in the script and
run it in SSMS (SQL Server 2017 or newer). The script creates the database
`orbital_sentinel_v2` with the same keys, foreign keys and checks, loads the CSVs,
generates the forecast time grid in SQL and rebuilds the five views. It then
compares row counts, view counts, the time grids and the sums of miss distances
and Pc per run with the values PostgreSQL had at export time, and ends with
`ALL CHECKS PASSED` when they all match. The script header lists the type changes
SQL Server forces (for example `TIMESTAMPTZ` becomes `DATETIMEOFFSET`). After the
script has run, `BACKUP DATABASE orbital_sentinel_v2 TO DISK = '...' WITH
COMPRESSION, CHECKSUM` makes a `.bak` that restores directly on the same SQL
Server version or newer.

### Raw store (MongoDB)

`pipeline/mongo/load_raw.py` keeps every landed file as it arrived, in a
MongoDB database (MongoDB Atlas free tier is enough: about 125 MB for the two
snapshots). Each GP record is stored once per `GP_ID` with the snapshots that
contained it; a record whose content changed between files goes to
`gp_conflict` instead of overwriting. Settings come from `MONGODB_URI` and
`MONGODB_DB` in `.env`.

```
pip install -r pipeline/mongo/requirements.txt
python pipeline/mongo/load_raw.py --landing pipeline/data/raw --dry-run   # counts only, no connection
python pipeline/mongo/load_raw.py --landing pipeline/data/raw
python pipeline/mongo/load_raw.py --verify     # per-snapshot counts against PostgreSQL
```

### Daily job

`pipeline/daily.py` chains the whole pipeline: download, engine run, landing,
PostgreSQL load, Pc, MongoDB, validation and the console rebuild. It stops at
the first step that fails and logs to `logs/daily_<stamp>.log`.

```
python pipeline/daily.py --dry-run           # print the steps
python pipeline/daily.py --from-landing      # no download or engine run: load and check what is landed
python pipeline/daily.py                     # one full run (downloads from Space-Track)
python pipeline/daily.py --print-schedule    # show the scheduler entry, register nothing
python pipeline/daily.py --install-schedule  # Windows Task Scheduler; prints a cron line elsewhere
```

The schedule runs at 18:30 UTC, after Space-Track's daily boxscore update at
17:00 UTC, and respects its limits (GP at most once an hour). Nothing is
scheduled until you run `--install-schedule`.

<details>
<summary>Legacy SQLite v1 setup for Assessment 1</summary>

The first implementation used SQLite for a single snapshot and requires only the Python standard library.

| File | Purpose |
|---|---|
| `ingest.py` | Extract, validate and load each source file in one transaction. Re-runs skip files already loaded (SHA256 hash). Bad records go to `ingest_reject`. |
| `validate.py` | Runs every named query in `sql/03_validation.sql` and prints the results. |
| `sql/01_schema.sql` | Tables, constraints, indexes. |
| `sql/02_generated.sql` | Datasets generated in SQL (forecast time grid, regimes, object types) and curated views. |
| `sql/03_validation.sql` | Validation checks and example downstream queries. |
| `export.py` | Writes the database as CSV files and as a SQL Server script for SSMS (and, with `--sqlite-dump`, as a SQLite SQL dump). |
| `run_all.sh` | Rebuilds the database from `data/raw/`, runs the checks and writes the exports. |
| `results/` | Output of the last validation run. |

Sources (put them in `pipeline/data/raw/`, which is git-ignored):

- GP catalog, JSON: Space-Track `class/gp`
- Boxscore, CSV: Space-Track `class/boxscore` (not basic SSA data, not redistributed)
- Conjunction alerts, CSV: `python main.py --full` in the repository root
- Public CDMs, JSON: Space-Track `class/cdm_public` (absent from the October snapshot, not redistributed)

```bash
python pipeline/ingest.py --db pipeline/db/orbital_sentinel.db \
  --gp pipeline/data/raw/gp_catalog_20261031.json \
  --boxscore pipeline/data/raw/boxscore_20261031.csv --boxscore-date 2026-10-31 \
  --alerts pipeline/data/raw/conjunction_alerts_20261031T161840Z.csv \
  --engine-run-id 20261031T161840Z --window-start "2026-10-31 16:18:40"
python pipeline/validate.py --db pipeline/db/orbital_sentinel.db
python pipeline/export.py --db pipeline/db/orbital_sentinel.db --out pipeline/db/export
```

Or all three in one go, with no Space Track account needed once the raw files
are in `data/raw/`:

```bash
bash pipeline/run_all.sh
```

### Opening the database

- **SQLite** (`db/orbital_sentinel.db`): open directly in DBeaver, DB Browser for
  SQLite or the `sqlite3` shell. `export.py --sqlite-dump` also writes it as a
  plain SQL dump.
- **SQL Server / SSMS**: copy `db/export/csv/` to a folder the SQL Server service
  can read, set `@csv_dir` at the top of `db/export/orbital_sentinel_mssql.sql`
  and run the script (SQL Server 2017 or newer). It creates the tables with the
  same constraints, loads the CSVs, rebuilds the SQL generated tables and views,
  and ends with a short validation.
- **CSV**: `db/export/csv/` has one file per table, for Excel or any other tool.

</details>

Orbital data: U.S. Space Command, via Space-Track.org.

