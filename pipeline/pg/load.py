"""Orbital Sentinel -- PostgreSQL loader (version 2: several snapshots in one database).

Loads everything found in the landing zone, oldest snapshot first:

    python pipeline/pg/load.py --landing pipeline/data/raw

or single files:

    python pipeline/pg/load.py --gp pipeline/data/raw/gp_catalog_20261209.json
    python pipeline/pg/load.py --engine-run pipeline/data/raw/engine_run_20261209T170441Z.json \
        --alerts pipeline/data/raw/conjunction_alerts_20261209T170441Z.csv

Landing-zone names decide what a file is and which snapshot it belongs to:
    gp_catalog_YYYYMMDD.json, boxscore_YYYYMMDD.csv, cdm_public_YYYYMMDDTHHMMSSZ.json,
    engine_run_<RUN>.json (main.py run summary) or engine_run_<RUN>.log (engine log),
    conjunction_alerts_<RUN>.csv, with RUN = YYYYMMDDTHHMMSSZ (its date = the snapshot screened).

Rules kept from version 1: one transaction per file, a file whose SHA256 already loaded is
skipped, rejected records are stored whole (JSONB) with the reason, the database constraints
back up the Python checks. Connection settings come from the PG* variables in .env.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psycopg
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
OBJECT_TYPES = {"PAYLOAD", "ROCKET BODY", "DEBRIS", "UNKNOWN", "TBA"}
MAX_PHYSICAL_SPEED_KM_S = 22.0     # about twice escape velocity: anything faster is impossible in LEO
BOX_INT_COLS = ["ORBITAL_TBA", "ORBITAL_PAYLOAD_COUNT", "ORBITAL_ROCKET_BODY_COUNT", "ORBITAL_DEBRIS_COUNT",
                "ORBITAL_TOTAL_COUNT", "DECAYED_PAYLOAD_COUNT", "DECAYED_ROCKET_BODY_COUNT",
                "DECAYED_DEBRIS_COUNT", "DECAYED_TOTAL_COUNT", "COUNTRY_TOTAL"]


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def num(v, name, required=True, cast=float):
    if v is None or (isinstance(v, str) and not v.strip()):
        if required:
            raise ValueError(f"{name} is missing")
        return None
    return cast(float(v)) if cast is int else cast(v)


def ts(v, name=None, required=False):
    """ISO-8601 text from Space-Track (no zone, always UTC) -> aware datetime."""
    if not v:
        if required:
            raise ValueError(f"{name} is missing")
        return None
    return datetime.fromisoformat(str(v).replace(" ", "T")).replace(tzinfo=timezone.utc)


def day(v):
    return datetime.strptime(v[:10], "%Y-%m-%d").date() if v else None


def fold_angle(x: float) -> float:
    """360.0 is the same angle as 0.0: fold into [0, 360) instead of rejecting the record."""
    return x % 360.0


def teme_to_geodetic(x: float, y: float, z: float, t: datetime) -> tuple[float, float]:
    """TEME position -> geodetic latitude/longitude (WGS84), rotating by GMST (IAU 1982)."""
    jd = t.timestamp() / 86400.0 + 2440587.5
    T = (jd - 2451545.0) / 36525.0
    gmst_s = 67310.54841 + (876600 * 3600 + 8640184.812866) * T + 0.093104 * T * T - 6.2e-6 * T ** 3
    theta = math.radians((gmst_s % 86400.0) / 240.0)          # 240 s of time per degree
    lon = math.degrees(math.atan2(y, x) - theta)
    lon = (lon + 180.0) % 360.0 - 180.0
    a, f = 6378.137, 1 / 298.257223563
    e2 = f * (2 - f)
    p = math.hypot(x, y)
    lat = math.atan2(z, p * (1 - e2))
    for _ in range(5):                                         # converges to < 1 mm in a few steps
        n = a / math.sqrt(1 - e2 * math.sin(lat) ** 2)
        lat = math.atan2(z + e2 * n * math.sin(lat), p)
    return math.degrees(lat), lon


def copy_rows(cur, table: str, cols: list[str], rows: list[tuple]) -> None:
    with cur.copy(f"COPY {table} ({', '.join(cols)}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row(r)


# --------------------------------------------------------------------------- #
# load run bookkeeping
# --------------------------------------------------------------------------- #
class Run:
    """One ingestion_run row and one transaction per file; a failure rolls the file back."""
    failures = 0                                          # files that failed in this process (exit code)

    def __init__(self, con: psycopg.Connection, source: str, path: Path):
        self.con, self.source, self.path = con, source, path
        self.run_id = f"{source}_{utcnow():%Y%m%dT%H%M%S%fZ}"
        self.read = self.loaded = self.rejected = 0
        self.rejects: list[tuple] = []
        self.skip = False

    def __enter__(self):
        self.digest, self.size, self.started = sha256(self.path), self.path.stat().st_size, utcnow()
        done = self.con.execute(
            "SELECT run_id FROM ingestion_run WHERE source=%s AND file_sha256=%s AND status='succeeded'",
            (self.source, self.digest)).fetchone()
        self.con.commit()
        self.cur = self.con.cursor()
        if done:
            self.skip = True
            self.cur.execute("INSERT INTO ingestion_run(run_id,source,file_name,file_sha256,file_bytes,started_utc,"
                             "finished_utc,status) VALUES (%s,%s,%s,%s,%s,%s,%s,'skipped')",
                             (self.run_id, self.source, self.path.name, self.digest, self.size, self.started, utcnow()))
            self.con.commit()
            print(f"[{self.source}] {self.path.name} already loaded by {done[0]} -- skipped")
            return self
        self.cur.execute("INSERT INTO ingestion_run(run_id,source,file_name,file_sha256,file_bytes,started_utc,status)"
                         " VALUES (%s,%s,%s,%s,%s,%s,'running')",
                         (self.run_id, self.source, self.path.name, self.digest, self.size, self.started))
        self.t0 = time.perf_counter()
        return self

    def reject(self, key, reason: str, raw) -> None:
        self.rejected += 1
        self.rejects.append((self.run_id, None if key is None else str(key), reason, json.dumps(raw, default=str)))

    def __exit__(self, exc_type, exc, tb):
        if self.skip:
            return False
        if exc_type is not None:
            self.con.rollback()
            # keep the real hash and size, so a failed file can be identified later
            self.con.execute("INSERT INTO ingestion_run(run_id,source,file_name,file_sha256,file_bytes,started_utc,"
                             "finished_utc,status,error) VALUES (%s,%s,%s,%s,%s,%s,%s,'failed',%s)",
                             (self.run_id, self.source, self.path.name, self.digest, self.size, self.started,
                              utcnow(), f"{exc_type.__name__}: {exc}"[:2000]))
            self.con.commit()
            Run.failures += 1
            print(f"[{self.source}] {self.path.name} FAILED and rolled back: {exc}")
            return True                                   # recorded; carry on with the next file
        if self.rejects:
            copy_rows(self.cur, "ingest_reject", ["run_id", "record_key", "reason", "raw_record"], self.rejects)
        self.cur.execute("UPDATE ingestion_run SET finished_utc=%s, rows_read=%s, rows_loaded=%s, rows_rejected=%s,"
                         " status='succeeded' WHERE run_id=%s",
                         (utcnow(), self.read, self.loaded, self.rejected, self.run_id))
        self.con.commit()
        print(f"[{self.source}] {self.path.name}: read {self.read:,}  loaded {self.loaded:,}  "
              f"rejected {self.rejected:,}  in {time.perf_counter() - self.t0:.1f}s")
        return False


# --------------------------------------------------------------------------- #
# source loaders
# --------------------------------------------------------------------------- #
def snapshot_of(path: Path) -> str:
    m = re.search(r"(\d{8})", path.name)
    if not m:
        raise SystemExit(f"cannot tell the snapshot date from {path.name}")
    return m.group(1)


def gp_record(r: dict) -> tuple[tuple, tuple, tuple]:
    """Validate and convert one GP record -> (space_object, element_set, member) tuples."""
    otype = (r.get("OBJECT_TYPE") or "").strip()
    if otype not in OBJECT_TYPES:
        raise ValueError(f"unknown OBJECT_TYPE {otype!r}")
    l1, l2 = r.get("TLE_LINE1") or "", r.get("TLE_LINE2") or ""
    if len(l1) != 69 or len(l2) != 69:
        raise ValueError("TLE line length != 69")
    norad, gp_id = num(r.get("NORAD_CAT_ID"), "NORAD_CAT_ID", cast=int), num(r.get("GP_ID"), "GP_ID", cast=int)
    mm, ecc = num(r.get("MEAN_MOTION"), "MEAN_MOTION"), num(r.get("ECCENTRICITY"), "ECCENTRICITY")
    inc = num(r.get("INCLINATION"), "INCLINATION")
    if mm <= 0:
        raise ValueError("MEAN_MOTION must be > 0")
    if not 0 <= ecc < 1:
        raise ValueError("ECCENTRICITY outside [0, 1)")
    if not 0 <= inc <= 180:
        raise ValueError("INCLINATION outside [0, 180]")
    angles = [fold_angle(num(r.get(k), k)) for k in ("RA_OF_ASC_NODE", "ARG_OF_PERICENTER", "MEAN_ANOMALY")]
    rcs = r.get("RCS_SIZE") or None
    if rcs not in (None, "SMALL", "MEDIUM", "LARGE"):
        raise ValueError(f"unknown RCS_SIZE {rcs!r}")
    eph = num(r.get("EPHEMERIS_TYPE"), "EPHEMERIS_TYPE", False, int)
    obj = (norad, r.get("OBJECT_ID") or None, r.get("OBJECT_NAME") or None, otype, r.get("COUNTRY_CODE") or None,
           day(r.get("LAUNCH_DATE")), r.get("SITE") or None, rcs)
    elset = (gp_id, norad, ts(r.get("EPOCH"), "EPOCH", True), mm, ecc, inc, *angles,
             *(num(r.get(k), k, False) for k in ("BSTAR", "MEAN_MOTION_DOT", "MEAN_MOTION_DDOT", "SEMIMAJOR_AXIS",
                                                   "PERIOD", "APOAPSIS", "PERIAPSIS")),
             num(r.get("REV_AT_EPOCH"), "REV_AT_EPOCH", False, int), num(r.get("ELEMENT_SET_NO"), "ELEMENT_SET_NO", False, int),
             eph, r.get("CLASSIFICATION_TYPE") or None, ts(r.get("CREATION_DATE")), l1, l2)
    member = (norad, gp_id, day(r.get("DECAY_DATE")))
    return obj, elset, member


ELSET_COLS = ["gp_id", "norad_cat_id", "epoch_utc", "mean_motion_rev_day", "eccentricity", "inclination_deg",
              "raan_deg", "arg_pericenter_deg", "mean_anomaly_deg", "bstar", "mean_motion_dot", "mean_motion_ddot",
              "semimajor_axis_km", "period_min", "apoapsis_km", "periapsis_km", "rev_at_epoch", "element_set_no",
              "ephemeris_type", "classification_type", "creation_date_utc", "tle_line1", "tle_line2"]
OBJ_COLS = ["norad_cat_id", "object_id", "object_name", "object_type", "country_code", "launch_date", "site", "rcs_size"]


def load_gp(con, path: Path):
    snap = snapshot_of(path)
    with Run(con, "gp", path) as run:
        if run.skip:
            return
        records = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("GP file is not a JSON array (Space-Track error envelope?)")
        objs, elsets, members, seen = [], [], [], set()
        for r in records:
            run.read += 1
            try:
                o, e, m = gp_record(r)
                if o[0] in seen:
                    raise ValueError("NORAD_CAT_ID appears twice in this file")
                seen.add(o[0])
                objs.append(o), elsets.append(e), members.append(m)
            except (ValueError, TypeError) as exc:
                run.reject(r.get("GP_ID"), str(exc), r)

        # download time: the extraction manifest if there is one, else the newest record in the file
        manifest = path.with_name(f"manifest_{snap}.json")
        if manifest.exists():
            snap_utc = ts(json.loads(manifest.read_text())["sources"]["gp"]["downloaded_utc"].rstrip("Z"))
        else:
            snap_utc = max(e[20] for e in elsets if e[20])
        cur = run.cur
        cur.execute("INSERT INTO catalog_snapshot VALUES (%s,%s,%s,%s)", (snap, snap_utc, len(records), run.run_id))
        cur.execute("INSERT INTO country(spadoc_cd) SELECT unnest(%s::text[]) ON CONFLICT DO NOTHING",
                    (sorted({o[4] for o in objs if o[4]}),))

        # stage, then merge: objects keep the newest snapshot's metadata, element sets are stored once
        cur.execute(f"CREATE TEMP TABLE st_obj (LIKE space_object INCLUDING DEFAULTS) ON COMMIT DROP")
        copy_rows(cur, "st_obj", OBJ_COLS + ["first_snapshot_id", "last_snapshot_id"],
                  [o + (snap, snap) for o in objs])
        upd = ", ".join(f"{c} = CASE WHEN EXCLUDED.last_snapshot_id >= space_object.last_snapshot_id "
                        f"THEN EXCLUDED.{c} ELSE space_object.{c} END" for c in OBJ_COLS[1:])
        cur.execute(f"INSERT INTO space_object SELECT * FROM st_obj ON CONFLICT (norad_cat_id) DO UPDATE SET {upd},"
                    " first_snapshot_id = LEAST(space_object.first_snapshot_id, EXCLUDED.first_snapshot_id),"
                    " last_snapshot_id = GREATEST(space_object.last_snapshot_id, EXCLUDED.last_snapshot_id)")

        cur.execute("CREATE TEMP TABLE st_elset (LIKE element_set INCLUDING DEFAULTS) ON COMMIT DROP")
        copy_rows(cur, "st_elset", ELSET_COLS + ["first_ingestion_run_id"], [e + (run.run_id,) for e in elsets])
        # an element set already stored must be byte-identical; otherwise the source changed history
        changed = cur.execute("SELECT count(*) FROM st_elset s JOIN element_set e USING (gp_id) "
                              "WHERE (s.tle_line1, s.tle_line2, s.epoch_utc) <> (e.tle_line1, e.tle_line2, e.epoch_utc)"
                              ).fetchone()[0]
        if changed:
            raise ValueError(f"{changed} element sets differ from the stored version with the same GP_ID")
        new = cur.execute("INSERT INTO element_set SELECT * FROM st_elset ON CONFLICT (gp_id) DO NOTHING").rowcount

        copy_rows(cur, "snapshot_member", ["snapshot_id", "norad_cat_id", "gp_id", "decay_date", "ingestion_run_id"],
                  [(snap, *m, run.run_id) for m in members])
        run.loaded = len(members)
        print(f"[gp] snapshot {snap}: {new:,} new element sets, {len(members) - new:,} reused from earlier snapshots")


def load_boxscore(con, path: Path):
    snap = snapshot_of(path)
    with Run(con, "boxscore", path) as run:
        if run.skip:
            return
        reader = csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig")))
        missing = {"COUNTRY", "SPADOC_CD", *BOX_INT_COLS} - set(reader.fieldnames or [])
        if missing:
            raise ValueError(f"boxscore header missing {sorted(missing)}")
        names, rows = {}, []
        for r in reader:
            run.read += 1
            code = (r["SPADOC_CD"] or "").strip()
            if code == "ALL":                                  # grand total: kept aside for reconciliation
                run.reject("ALL", "aggregate row (not an owner)", r)
                continue
            try:
                v = [num(r[c], c, cast=int) for c in BOX_INT_COLS]
                if v[4] != sum(v[0:4]) or v[8] != sum(v[5:8]) or v[9] != v[4] + v[8]:
                    raise ValueError("counts do not add up")
                if min(v) < 0:
                    raise ValueError("negative count")
                names[code] = r["COUNTRY"].strip()
                rows.append((snap, code, *v, run.run_id))
            except (ValueError, TypeError) as exc:
                run.reject(code, str(exc), r)
        run.cur.execute("INSERT INTO country(spadoc_cd, country_name) SELECT * FROM unnest(%s::text[], %s::text[]) "
                        "ON CONFLICT (spadoc_cd) DO UPDATE SET country_name = EXCLUDED.country_name",
                        (list(names), list(names.values())))
        cols = ["snapshot_id", "spadoc_cd"] + [c.lower() for c in BOX_INT_COLS] + ["ingestion_run_id"]
        copy_rows(run.cur, "country_boxscore", cols, rows)
        run.loaded = len(rows)


def engine_summary(path: Path) -> dict:
    """main.py run summary (JSON), or the engine log for runs whose summary was not kept."""
    run_id = re.search(r"(\d{8}T\d{6}Z)", path.name).group(1)
    if path.suffix == ".json":
        s = json.loads(path.read_text(encoding="utf-8"))
        return {"engine_run_id": run_id, "window_start_utc": datetime.fromisoformat(s["window_start_utc"]),
                "window_hours": s["window_hours"], "step_minutes": s["step_minutes"], "threshold_km": s["threshold_km"],
                "screening_radius_km": s["screening_radius_km"], "max_epoch_age_days": s["max_epoch_age_days"],
                "objects_screened": s["objects"], "distinct_encounters": s["distinct_encounters"],
                "wall_clock_s": s.get("wall_clock_seconds")}
    log = path.read_text(encoding="utf-8", errors="replace")

    def grab(pattern):
        m = re.search(pattern, log)
        if not m:
            raise ValueError(f"engine log has no line matching {pattern!r}")
        return m.group(1).replace(",", "")
    return {"engine_run_id": run_id,
            "window_start_utc": datetime.strptime(run_id, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc),
            "window_hours": float(grab(r"window=([\d.]+) h")), "step_minutes": float(grab(r"step=([\d.]+) min")),
            "threshold_km": float(grab(r"threshold=([\d.]+) km")), "screening_radius_km": float(grab(r"radius ([\d.]+) km")),
            "max_epoch_age_days": float(grab(r"max_epoch_age=([\d.]+) d")),
            "objects_screened": int(grab(r"objects propagated\s*:\s*([\d,]+)")),
            "distinct_encounters": int(grab(r"into ([\d,]+) distinct encounters")),
            "wall_clock_s": float(grab(r"wall clock\s*:\s*([\d.]+) s"))}


def load_engine_run(con, path: Path, snap: str | None = None):
    with Run(con, "engine_run", path) as run:
        if run.skip:
            return
        s = engine_summary(path)
        run.read = 1
        speed = (s["screening_radius_km"] - s["threshold_km"]) / (s["step_minutes"] * 60 / 2)   # R = d + v*dt/2
        run.cur.execute(
            "INSERT INTO engine_run VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (s["engine_run_id"], snap or s["engine_run_id"][:8], s["window_start_utc"], s["window_hours"],
             s["step_minutes"], s["threshold_km"], round(speed, 3), s["screening_radius_km"], s["max_epoch_age_days"],
             s["objects_screened"], s["distinct_encounters"], s["wall_clock_s"], run.run_id))
        grid = run.cur.execute("SELECT build_time_grid(%s)", (s["engine_run_id"],)).fetchone()[0]
        run.loaded = 1
        print(f"[engine_run] {s['engine_run_id']}: screening speed {speed:.1f} km/s, {grid:,} time-grid rows generated")


def load_alerts(con, path: Path):
    run_id = re.search(r"(\d{8}T\d{6}Z)", path.name).group(1)
    with Run(con, "alerts", path) as run:
        if run.skip:
            return
        er = run.cur.execute("SELECT snapshot_id, screening_speed_km_s FROM engine_run WHERE engine_run_id=%s",
                             (run_id,)).fetchone()
        if not er:
            raise ValueError(f"engine run {run_id} is not loaded; load engine_run_{run_id}.json/.log first")
        snap, vmax = er
        members = {r[0] for r in run.cur.execute("SELECT norad_cat_id FROM snapshot_member WHERE snapshot_id=%s", (snap,))}
        rows, seen = [], set()
        with path.open(newline="", encoding="utf-8") as fh:
            for r in csv.DictReader(fh):
                run.read += 1
                try:
                    n1, n2 = int(r["norad_1"]), int(r["norad_2"])
                    if n1 == n2:
                        raise ValueError("an object cannot approach itself")
                    a, b = ("1", "2") if n1 < n2 else ("2", "1")     # canonical order: smaller NORAD first
                    pair = (min(n1, n2), max(n1, n2))
                    if pair in seen:
                        raise ValueError("pair appears twice in this run")
                    if not {n1, n2} <= members:
                        raise ValueError(f"object not in snapshot {snap}")
                    tca = datetime.strptime(r["tca_utc"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
                    miss, speed = float(r["miss_distance_km"]), float(r["relative_speed_km_s"])
                    if miss < 0:
                        raise ValueError("negative miss distance")
                    if not 0 <= speed <= MAX_PHYSICAL_SPEED_KM_S:
                        raise ValueError(f"relative speed {speed:.2f} km/s is physically impossible")
                    x, y, z = float(r["x_km"]), float(r["y_km"]), float(r["z_km"])
                    lat, lon = teme_to_geodetic(x, y, z, tca)
                    lat, lon = round(lat, 4), round(lon, 4)
                    if lon >= 180.0:                             # rounding can push 179.99996 to 180.0
                        lon -= 360.0
                    seen.add(pair)
                    rows.append((run_id, snap, *pair, tca, r[f"name_{a}"], r[f"name_{b}"], r[f"type_{a}"], r[f"type_{b}"],
                                 miss, speed, speed > vmax, float(r["altitude_km"]), x, y, z, lat, lon,
                                 str(r.get("refined", "")).strip().lower() == "true", run.run_id))
                except (ValueError, KeyError) as exc:
                    run.reject(f'{r.get("norad_1")}-{r.get("norad_2")}', str(exc), r)
        part = f"conjunction_alert_r{run_id.lower()}"
        run.cur.execute(f"CREATE TABLE IF NOT EXISTS {part} PARTITION OF conjunction_alert FOR VALUES IN ('{run_id}')")
        copy_rows(run.cur, "conjunction_alert",
                  ["engine_run_id", "snapshot_id", "norad_1", "norad_2", "tca_utc", "name_1", "name_2", "type_1",
                   "type_2", "miss_distance_km", "relative_speed_km_s", "above_screening_speed", "altitude_km",
                   "x_km", "y_km", "z_km", "lat_deg", "lon_deg", "refined", "ingestion_run_id"], rows)
        run.loaded = len(rows)


def load_cdm(con, path: Path):
    snap = snapshot_of(path)
    with Run(con, "cdm", path) as run:
        if run.skip:
            return
        records = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(records, list):
            raise ValueError("CDM file is not a JSON array")
        stored = {r[0] for r in run.cur.execute("SELECT cdm_id FROM cdm_public")}
        rows = []
        for r in records:
            run.read += 1
            try:
                cid = num(r.get("CDM_ID"), "CDM_ID", cast=int)
                if cid in stored:
                    raise ValueError("CDM already stored from an earlier download")
                pc = num(r.get("PC"), "PC", False)
                if pc is not None and not 0 <= pc <= 1:
                    raise ValueError("PC outside [0, 1]")
                rows.append((cid, snap, ts(r.get("CREATED")), ts(r.get("TCA"), "TCA", True), num(r.get("MIN_RNG"), "MIN_RNG"),
                             pc, num(r.get("SAT_1_ID"), "SAT_1_ID", cast=int), r.get("SAT_1_NAME"), r.get("SAT1_OBJECT_TYPE"),
                             r.get("SAT1_RCS"), num(r.get("SAT_2_ID"), "SAT_2_ID", cast=int), r.get("SAT_2_NAME"),
                             r.get("SAT2_OBJECT_TYPE"), r.get("SAT2_RCS"),
                             None if r.get("EMERGENCY_REPORTABLE") is None else r["EMERGENCY_REPORTABLE"] == "Y",
                             run.run_id))
                stored.add(cid)
            except (ValueError, TypeError) as exc:
                run.reject(r.get("CDM_ID"), str(exc), r)
        copy_rows(run.cur, "cdm_public",
                  ["cdm_id", "snapshot_id", "created_utc", "tca_utc", "min_rng_m", "pc", "sat_1_id", "sat_1_name",
                   "sat1_object_type", "sat1_rcs", "sat_2_id", "sat_2_name", "sat2_object_type", "sat2_rcs",
                   "emergency_reportable", "ingestion_run_id"], rows)
        run.loaded = len(rows)


# --------------------------------------------------------------------------- #
def connect() -> psycopg.Connection:
    load_dotenv(ROOT / ".env")                                  # PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE
    import os
    db = os.getenv("PGDATABASE", "orbital_sentinel")
    with psycopg.connect(dbname="postgres", autocommit=True) as admin:
        if not admin.execute("SELECT 1 FROM pg_database WHERE datname=%s", (db,)).fetchone():
            admin.execute(f'CREATE DATABASE "{db}"')
            print(f"created database {db}")
        # every session (pgAdmin, psql, this loader) shows timestamps in UTC, like the sources
        admin.execute(f'ALTER DATABASE "{db}" SET timezone TO \'UTC\'')
    con = psycopg.connect(dbname=db)
    # 04_pc.sql only creates the (empty) pc_estimate table here, so validate.py runs on a fresh database;
    # pc.py fills it, and V14 fails for any run it has not scored yet
    for f in ("01_schema.sql", "02_generated.sql", "04_pc.sql"):
        con.execute((HERE / f).read_text(encoding="utf-8"))
    con.commit()
    return con


def landing_plan(raw: Path) -> list[tuple]:
    """Every file of the landing zone, in an order that satisfies the foreign keys."""
    plan = []
    for gp in sorted(raw.glob("gp_catalog_*.json")):
        snap = snapshot_of(gp)
        plan.append((load_gp, gp))
        plan += [(load_boxscore, p) for p in sorted(raw.glob(f"boxscore_{snap}.csv"))]
        plan += [(load_cdm, p) for p in sorted(raw.glob(f"cdm_public_{snap}T*.json"))]
        for alerts in sorted(raw.glob(f"conjunction_alerts_{snap}T*.csv")):
            run_id = re.search(r"(\d{8}T\d{6}Z)", alerts.name).group(1)
            summary = next((p for ext in (".json", ".log") for p in [raw / f"engine_run_{run_id}{ext}"] if p.exists()), None)
            if summary is None:
                print(f"skipping {alerts.name}: no engine_run_{run_id}.json or .log next to it")
                continue
            plan += [(load_engine_run, summary), (load_alerts, alerts)]
    return plan


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Load Orbital Sentinel sources into PostgreSQL.")
    ap.add_argument("--landing", type=Path, help="load every file found in this landing folder")
    ap.add_argument("--gp", type=Path)
    ap.add_argument("--boxscore", type=Path)
    ap.add_argument("--cdm", type=Path)
    ap.add_argument("--engine-run", type=Path, help="engine_run_<RUN>.json or .log")
    ap.add_argument("--alerts", type=Path)
    a = ap.parse_args(argv)

    con = connect()
    if a.landing:
        plan = landing_plan(a.landing)
    else:
        plan = [(f, p) for f, p in ((load_gp, a.gp), (load_boxscore, a.boxscore), (load_cdm, a.cdm),
                                    (load_engine_run, a.engine_run), (load_alerts, a.alerts)) if p]
    for loader, path in plan:
        loader(con, path)
    con.close()
    if Run.failures:
        print(f"{Run.failures} file(s) failed; see ingestion_run.error")
    return 1 if Run.failures else 0


if __name__ == "__main__":
    sys.exit(main())
