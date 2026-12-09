# Ingestion pipeline

Loads the project's sources into a SQLite database that follows the data dictionary.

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
- Public CDMs, JSON: Space-Track `class/cdm_public` (loader written, data pending, not redistributed)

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

### PostgreSQL version (several snapshots)

`pipeline/pg/` keeps every catalog download as its own snapshot (31 Oct and 9 Dec so far)
in one PostgreSQL database. Connection settings come from the `PG*` lines in `.env`
(see `.env.example`).

```
pip install -r pipeline/pg/requirements.txt
python pipeline/pg/load.py --landing pipeline/data/raw     # creates the database if needed, loads every file
python pipeline/pg/validate.py                             # exit code 1 if a check fails
```

The loader reads file names from the landing zone: `gp_catalog_YYYYMMDD.json`,
`boxscore_YYYYMMDD.csv`, `cdm_public_YYYYMMDDTHHMMSSZ.json`,
`engine_run_<RUN>.json` (the run summary from `logs/`) or `engine_run_<RUN>.log`,
and `conjunction_alerts_<RUN>.csv`. Each file loads once (SHA256), in one transaction.

The SQLite version needs only the Python standard library.

Orbital data: U.S. Space Command, via Space-Track.org.
