"""Console inputs from the PostgreSQL database and the analysis outputs.

``console.py --from-db --run <engine_run_id>`` builds the page from one engine run and the
catalog snapshot that run screened (pinned: the page never mixes a run with a newer catalog).
This module also assembles the dashboard: 2028 forecast, encounters per altitude shell,
validation results, collision probability and the boids avoidance results.
"""
from __future__ import annotations

import csv
import importlib.util
import json
import math
import os
from collections import Counter
from datetime import timezone
from decimal import Decimal
from pathlib import Path

import pandas as pd

import config

ANALYSIS = config.BASE_DIR / "analysis" / "output"
SHELL_KM = 25            # altitude shell width, the same as the forecast's density fit
TOP_OWNERS = 3           # owners coloured individually (3 hues pass all-pairs CVD checks); the rest are "Other"
SHORT_OWNER = {"US": "United States", "PRC": "China", "CIS": "Russia (CIS)", "UK": "United Kingdom",
               "FR": "France", "JPN": "Japan", "IND": "India", "ESA": "ESA", "GLOB": "Globalstar"}


def connect():
    from dotenv import load_dotenv
    import psycopg
    load_dotenv(config.BASE_DIR / ".env")                     # PG* settings; never printed
    return psycopg.connect(dbname=os.getenv("PGDATABASE", "orbital_sentinel"))


def _has_table(con, name: str) -> bool:
    return con.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def load_run(con, run_id: str | None) -> dict:
    row = con.execute(
        "SELECT engine_run_id, snapshot_id, window_start_utc, window_hours, step_minutes, threshold_km, "
        "screening_speed_km_s, screening_radius_km, max_epoch_age_days, objects_screened, distinct_encounters, "
        "wall_clock_s FROM engine_run WHERE engine_run_id = COALESCE(%s, (SELECT max(engine_run_id) FROM engine_run))",
        (run_id,)).fetchone()
    if not row:
        raise SystemExit(f"No engine run {run_id or '(any)'} in the database; load it with pipeline/pg/load.py.")
    keys = ["engine_run_id", "snapshot_id", "window_start_utc", "window_hours", "step_minutes", "threshold_km",
            "screening_speed_km_s", "screening_radius_km", "max_epoch_age_days", "objects", "distinct_encounters",
            "wall_clock_seconds"]
    run = dict(zip(keys, row))
    run["window_start_utc"] = run["window_start_utc"].astimezone(timezone.utc).isoformat()
    return run


def load_alerts(con, run: dict) -> pd.DataFrame:
    pc = _has_table(con, "pc_estimate")
    sql = ("SELECT a.tca_utc, a.norad_1, a.norad_2, a.miss_distance_km, a.relative_speed_km_s, a.altitude_km, "
           "a.x_km, a.y_km, a.z_km, a.refined, a.lat_deg, a.lon_deg"
           + (", p.pc, p.pc_max" if pc else "") +
           " FROM conjunction_alert a"
           + (" LEFT JOIN pc_estimate p ON p.engine_run_id = a.engine_run_id AND p.norad_1 = a.norad_1 "
              "AND p.norad_2 = a.norad_2 AND p.sigma_km = 1" if pc else "") +
           " WHERE a.engine_run_id = %s ORDER BY a.miss_distance_km")
    cur = con.execute(sql, (run["engine_run_id"],))
    frame = pd.DataFrame(cur.fetchall(), columns=[d.name for d in cur.description])
    frame["tca"] = pd.to_datetime(frame["tca_utc"], utc=True)
    return frame


def load_population(con, run: dict, required: set[int]) -> list[dict]:
    """The run's screenable objects (SQL filter, check V7) plus every object named in an alert,
    as GP-style records with the element set each had in the screened snapshot."""
    cur = con.execute(
        "SELECT o.norad_cat_id, o.object_name, o.object_type, o.country_code, e.epoch_utc, e.mean_motion_rev_day, "
        "e.eccentricity, e.tle_line1, e.tle_line2 "
        "FROM snapshot_member m JOIN space_object o USING (norad_cat_id) JOIN element_set e USING (gp_id) "
        "WHERE m.snapshot_id = %s AND (m.norad_cat_id IN (SELECT norad_cat_id FROM v_screenable_object "
        "WHERE engine_run_id = %s) OR m.norad_cat_id = ANY(%s)) ORDER BY m.norad_cat_id",
        (run["snapshot_id"], run["engine_run_id"], sorted(required)))
    return [{"NORAD_CAT_ID": n, "OBJECT_NAME": name, "OBJECT_TYPE": typ, "COUNTRY_CODE": cc,
             "EPOCH": ep.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f"),
             "MEAN_MOTION": mm, "ECCENTRICITY": ecc, "TLE_LINE1": l1, "TLE_LINE2": l2}
            for n, name, typ, cc, ep, mm, ecc, l1, l2 in cur.fetchall()]


def owners_payload(con, codes: list[str | None]) -> tuple[list[int], dict]:
    """Owner index per object (top owners by count, then Other) and the legend."""
    counts = Counter(c or "—" for c in codes)
    top = [c for c, _ in counts.most_common(TOP_OWNERS)]
    names = dict(con.execute("SELECT spadoc_cd, country_name FROM country").fetchall())
    index = {c: i for i, c in enumerate(top)}
    other = len(top)

    def label(code):
        # Space-Track names are upper case and long ("COMMONWEALTH OF INDEPENDENT STATES")
        if code in SHORT_OWNER:
            return SHORT_OWNER[code]
        return (names.get(code) or code).title()
    legend = {"codes": top + ["OTHER"],
              "names": [label(c) for c in top] + ["Other owners"],
              "counts": [counts[c] for c in top] + [sum(v for c, v in counts.items() if c not in index)]}
    return [index.get(c or "—", other) for c in codes], legend


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
def shells(alerts: pd.DataFrame, altitudes: list[float], hours: float) -> dict:
    """Objects and sub-1 km encounters per day in each 25 km altitude shell (LEO)."""
    days = hours / 24.0
    lo, hi = 200, 2000
    edges = list(range(lo, hi + SHELL_KM, SHELL_KM))
    nb = len(edges) - 1
    obj = [0] * nb
    for a in altitudes:
        b = int((a - lo) // SHELL_KM)
        if 0 <= b < nb:
            obj[b] += 1
    enc1 = [0] * nb
    enc5 = [0] * nb
    for alt, miss in zip(alerts["altitude_km"], alerts["miss_distance_km"]):
        b = int((alt - lo) // SHELL_KM)
        if 0 <= b < nb:
            enc5[b] += 1
            enc1[b] += miss < 1
    # lt1km: the counts behind the rate, so the page can tell a rate that rests on a handful of encounters
    return {"lo_km": edges[:-1], "width_km": SHELL_KM, "objects": obj, "lt1km": [int(v) for v in enc1],
            "lt1km_per_day": [round(v / days, 2) for v in enc1], "lt5km_per_day": [round(v / days, 2) for v in enc5]}


def with_object_columns(alerts: pd.DataFrame, objects: list) -> pd.DataFrame:
    """Alerts with name_1/2 and type_1/2, which the overview needs for its Starlink split and
    type pairs. The engine's CSV has them; alerts read from the database do not, so they are
    filled from the objects the page carries. If any alerted object is missing from that list
    the frame is returned as it came: the panels then leave themselves out instead of miscounting."""
    need = [c for c in ("name_1", "name_2", "type_1", "type_2") if c not in alerts]
    if not need:
        return alerts
    name = {o.norad_id: o.name for o in objects}
    kind = {o.norad_id: o.object_type for o in objects}
    ids = pd.concat([alerts["norad_1"], alerts["norad_2"]]).astype(int)
    if not ids.isin(name.keys()).all():
        return alerts
    out = alerts.copy()
    for col in need:
        out[col] = out["norad_" + col[-1]].astype(int).map(name if col.startswith("name") else kind)
    return out


def overview(alerts: pd.DataFrame, start, hours: float, threshold_km: float) -> dict | None:
    """This run at a glance, from the full alert table (no database needed): headline counts,
    miss-distance and closing-speed distributions, encounters per object-type pair and per hour.
    `start` is the start of the window the engine screened: the hourly bins count from it."""
    if alerts is None:
        return None
    if not len(alerts):
        # a run that found nothing: the page says so instead of leaving the section out
        return {"encounters": 0, "threshold_km": float(threshold_km), "hours": float(hours)}
    days = hours / 24.0
    miss = alerts["miss_distance_km"].astype(float)
    out: dict = {
        "encounters": int(len(alerts)),
        "lt1km": int((miss < 1).sum()),
        "lt100m": int((miss < 0.1).sum()),
        "closest_km": float(miss.min()),
        "objects_involved": int(pd.concat([alerts["norad_1"], alerts["norad_2"]]).nunique()),
        "per_day": len(alerts) / days,
        "threshold_km": float(threshold_km),
        "hours": float(hours),
    }
    # the engine keeps the tightest approach per pair (logger.deduplicate); the page says so only
    # when this table really has one row per unordered pair
    a_id, b_id = alerts["norad_1"].astype(int), alerts["norad_2"].astype(int)
    pair_key = pd.MultiIndex.from_arrays([a_id.where(a_id <= b_id, b_id), b_id.where(a_id <= b_id, a_id)])
    out["one_row_per_pair"] = bool(not pair_key.has_duplicates)
    if "name_1" in alerts and "name_2" in alerts:
        # the pair behind the "closest approach" figure
        first = alerts.loc[miss.idxmin()]
        if isinstance(first["name_1"], str) and isinstance(first["name_2"], str):
            out["closest"] = {"name_1": first["name_1"], "name_2": first["name_2"]}
    # miss distance: 20 equal bins up to the screening threshold
    nb = 20
    width = threshold_km / nb
    idx = (miss / width).astype(int).clip(0, nb - 1)
    out["miss_hist"] = {"width_km": width, "counts": [int(v) for v in idx.value_counts().reindex(range(nb), fill_value=0)]}
    ss = None
    if "name_1" in alerts and "name_2" in alerts:
        # Starlink x Starlink apart: one operator arranges and steers both satellites, so those
        # crossings are not random and they do not follow the even-spread line the other pairs do
        sl_1 = alerts["name_1"].astype(str).str.startswith("STARLINK")
        sl_2 = alerts["name_2"].astype(str).str.startswith("STARLINK")
        ss = sl_1 & sl_2
        if not ss.any() or ss.all():
            ss = None
    if ss is not None:
        out["miss_hist"]["starlink_pairs"] = [int(v) for v in idx[ss].value_counts().reindex(range(nb), fill_value=0)]
        # the other pairs again, split by whether one of the two is a Starlink
        out["miss_hist"]["one_starlink_pairs"] = [int(v) for v in idx[sl_1 ^ sl_2].value_counts().reindex(range(nb), fill_value=0)]
    if "relative_speed_km_s" in alerts:
        v = alerts["relative_speed_km_s"].astype(float).dropna()
        if len(v):
            top = int(v.max()) + 1
            out["median_speed_km_s"] = float(v.median())
            out["max_speed_km_s"] = float(v.max())
            out["speed_hist"] = {"width_km_s": 1, "counts": [int(c) for c in v.astype(int).clip(0, top - 1).value_counts().reindex(range(top), fill_value=0)]}
    if "type_1" in alerts and "type_2" in alerts:
        # the engine's type spellings, folded into the console's four layers; pairs are unordered
        rank = {"PAYLOAD": 0, "ROCKET BODY": 1, "DEBRIS": 2}
        name = ["Payload", "Rocket body", "Debris", "Other"]
        a = alerts["type_1"].map(rank).fillna(3).astype(int)
        b = alerts["type_2"].map(rank).fillna(3).astype(int)
        lo, hi = a.where(a <= b, b), b.where(a <= b, a)
        frame = pd.DataFrame({"lo": lo, "hi": hi, "lt1": miss < 1})
        pairs = frame.groupby(["lo", "hi"]).agg(n=("lt1", "size"), lt1=("lt1", "sum")).reset_index()
        out["type_pairs"] = [{"pair": f"{name[r.lo]} × {name[r.hi]}", "debris": bool(r.lo == 2 or r.hi == 2),
                              "encounters": int(r.n), "lt1km": int(r.lt1)}
                             for r in pairs.sort_values("n", ascending=False).itertuples()]
    if "tca" in alerts:
        # whole hours of the screened window; refinement moves a few TCAs seconds past either end of
        # it, and those are counted in the first or the last hour
        n_hours = max(1, int(hours))
        h = ((alerts["tca"] - pd.Timestamp(start)).dt.total_seconds() // 3600).astype(int).clip(0, n_hours - 1)
        per_hour = lambda sel: [int(c) for c in h[sel].value_counts().reindex(range(n_hours), fill_value=0)]
        out["hourly"] = {"all": per_hour(slice(None)), "lt1km": per_hour(miss < 1)}
        if ss is not None:
            out["hourly"]["starlink_pairs"] = per_hour(ss)
            out["hourly"]["lt1km_starlink_pairs"] = per_hour(ss & (miss < 1))
    return out


def forecast(snapshot: str) -> dict | None:
    folder = ANALYSIS / f"forecast_{snapshot}"
    path = folder / "forecast_summary.json"
    if not path.exists():
        return None
    out = json.loads(path.read_text(encoding="utf-8"))
    # monthly LEO total (analyst objects excluded) from 2000, then the two trends to 2028
    hist = pd.read_csv(folder / "population_history_monthly.csv", parse_dates=["date"])
    hist = hist[hist["date"] >= "2000-01-01"]
    groups = [c for c in hist.columns if c not in ("date", "ANALYST")]
    out["history"] = {"date": hist["date"].dt.strftime("%Y-%m").tolist(),
                      "total": hist[groups].sum(axis=1).astype(int).tolist()}
    fc = pd.read_csv(folder / "population_forecast_2028.csv", parse_dates=["date"])
    fc = fc[fc["group"] != "ANALYST"].groupby("date")[["linear", "exponential"]].sum().reset_index()
    out["projection"] = {"date": fc["date"].dt.strftime("%Y-%m").tolist(),
                         "linear": fc["linear"].round().astype(int).tolist(),
                         "exponential": fc["exponential"].round().astype(int).tolist()}
    pairs = folder / "conjunction_forecast_2028.csv"
    if pairs.exists():
        with pairs.open(encoding="utf-8") as fh:
            out["pairs"] = [{k: (v if k == "pair" else float(v)) for k, v in r.items()}
                            for r in list(csv.DictReader(fh))[:6]]
    # per-model, per-group paths and per-pair rates for the dashboard's forecast explorer
    series = folder / "forecast_series.json"
    if series.exists():
        out["series"] = json.loads(series.read_text(encoding="utf-8"))
    return out


def boids(snapshot: str) -> dict | None:
    path = ANALYSIS / f"boids_{snapshot}" / "boids_summary.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


VALIDATION_SQL = config.BASE_DIR / "pipeline" / "pg" / "03_validation.sql"


def _validate_module():
    """pipeline/pg/validate.py, for its "-- name:" query parser (the folder is not a package)."""
    path = VALIDATION_SQL.parent / "validate.py"
    spec = importlib.util.spec_from_file_location("pg_validate", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def validation(con, run_id: str) -> list[dict]:
    """Every check in pipeline/pg/03_validation.sql: worst status and the rows for this run."""
    mod = _validate_module()
    rank = {"FAIL": 3, "WARN": 2, "PASS": 1, "INFO": 0}
    out = []
    sql_text = VALIDATION_SQL.read_text(encoding="utf-8")
    for name, sql in mod.queries(sql_text):
        if not name.startswith("V"):
            continue
        cur = con.execute(sql)
        cols = [d.name for d in cur.description]
        if "status" not in cols:
            continue
        rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        # keep the rows of this run (or rows without a run column: file- and snapshot-level checks)
        mine = [r for r in rows if r.get("engine_run_id") in (None, run_id)] or rows
        status = max((r["status"] for r in mine), key=lambda s: rank.get(s, 0), default="INFO")
        show = [{k: (round(v, 4) if isinstance(v, float) else v if isinstance(v, (int, type(None))) else str(v))
                 for k, v in r.items() if k != "status"} for r in mine[:4]]
        code, _, title = name.partition(" ")
        out.append({"id": code, "title": title, "status": status, "rows": show, "n_rows": len(mine)})
    return out


def pc_summary(con, run_id: str) -> dict | None:
    if not _has_table(con, "pc_estimate"):
        return None
    row = con.execute(
        "SELECT count(*), count(*) FILTER (WHERE pc >= 1e-4), count(*) FILTER (WHERE pc >= 1e-5), "
        "count(*) FILTER (WHERE pc >= 1e-6), max(pc), max(hbr_m), min(hbr_m) "
        "FROM pc_estimate WHERE engine_run_id = %s AND sigma_km = 1", (run_id,)).fetchone()
    if not row or not row[0]:
        return None
    out = {"sigma_km": 1, "alerts": row[0], "ge_1e4": row[1], "ge_1e5": row[2], "ge_1e6": row[3],
           "max_pc": row[4], "hbr_m_range": [row[6], row[5]], "cdm": []}
    # Q7 of the validation file: our Pc against the public CDMs' PC, one row per assumed sigma
    for name, sql in _validate_module().queries(VALIDATION_SQL.read_text(encoding="utf-8")):
        if name.startswith("Q7 "):
            cur = con.execute(sql)
            cols = [d.name for d in cur.description]
            # round(numeric) arrives as Decimal, which JSON cannot hold
            out["cdm"] = [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in zip(cols, r)}
                          for r in cur.fetchall() if r[0] == run_id]
    return out


def decode_borders(path: Path) -> list[list[list[float]]]:
    """Country borders from the world-atlas TopoJSON: every arc used by a country, as lon/lat lines."""
    topo = json.loads(path.read_text(encoding="utf-8"))
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    used = set()

    def walk(a):
        for x in a:
            if isinstance(x, list):
                walk(x)
            else:
                used.add(x if x >= 0 else ~x)            # negative index = arc reversed
    for g in topo["objects"]["countries"]["geometries"]:
        walk(g.get("arcs", []))
    lines = []
    for i in sorted(used):
        x = y = 0
        pts = []
        for dx, dy in topo["arcs"][i]:                     # delta-encoded, quantized
            x += dx
            y += dy
            pts.append([round(x * sx + tx, 2), round(y * sy + ty, 2)])
        lines.append(pts)
    return lines


SHORT_COUNTRY = {"United States of America": "United States", "Dem. Rep. Congo": "DR Congo",
                 "Central African Rep.": "C. African Rep.", "Bosnia and Herz.": "Bosnia & Herz."}


def _decoded_arcs(topo: dict) -> list[list[tuple[float, float]]]:
    """Every arc of a TopoJSON topology as absolute lon/lat points."""
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]
    out = []
    for arc in topo["arcs"]:
        x = y = 0
        pts = []
        for dx, dy in arc:                                 # delta-encoded, quantized
            x += dx
            y += dy
            pts.append((x * sx + tx, y * sy + ty))
        out.append(pts)
    return out


def _inside(lon: float, lat: float, ring: list[tuple[float, float]]) -> bool:
    """Even-odd point-in-polygon test in lon/lat."""
    hit = False
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        if (y1 > lat) != (y2 > lat) and lon < x1 + (lat - y1) * (x2 - x1) / (y2 - y1):
            hit = not hit
    return hit


def _label_point(ring: list[tuple[float, float]]) -> tuple[float, float, float]:
    """Area (km^2, flat approximation) and a point inside the ring for its label."""
    lat0 = sum(p[1] for p in ring) / len(ring)
    kx, ky = 111.32 * math.cos(math.radians(lat0)), 110.57    # km per degree near the ring
    a = cx = cy = 0.0
    for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]):
        c = x1 * y2 - x2 * y1                              # shoelace terms
        a += c
        cx += (x1 + x2) * c
        cy += (y1 + y2) * c
    if abs(a) < 1e-12:
        return 0.0, ring[0][0], ring[0][1]
    cx, cy = cx / (3 * a), cy / (3 * a)
    area = abs(a) / 2 * kx * ky
    if _inside(cx, cy, ring):
        return area, cx, cy
    # centroid outside (concave shapes such as Norway): middle of the widest span at the centroid's latitude
    xs = sorted(x1 + (cy - y1) * (x2 - x1) / (y2 - y1)
                for (x1, y1), (x2, y2) in zip(ring, ring[1:] + ring[:1]) if (y1 > cy) != (y2 > cy))
    spans = [(xs[i + 1] - xs[i], (xs[i] + xs[i + 1]) / 2) for i in range(0, len(xs) - 1, 2)]
    return area, (max(spans)[1] if spans else cx), cy


def country_labels(path: Path) -> list[list]:
    """One label per country: [name, lon, lat, area_km2] at a point inside its largest polygon."""
    topo = json.loads(path.read_text(encoding="utf-8"))
    arcs = _decoded_arcs(topo)
    out = []
    for g in topo["objects"]["countries"]["geometries"]:
        name = (g.get("properties") or {}).get("name")
        polys = g.get("arcs", [])
        if not name or not polys:
            continue
        if g["type"] == "Polygon":
            polys = [polys]
        best = (0.0, 0.0, 0.0)
        for poly in polys:
            ring: list[tuple[float, float]] = []
            for i in poly[0]:                              # outer ring only; holes do not move the label much
                pts = arcs[i] if i >= 0 else arcs[~i][::-1]  # negative index = arc reversed
                ring.extend(pts if not ring else pts[1:])   # consecutive arcs share their end point
            # unwrap longitudes so a ring across the antimeridian (Fiji, Chukotka) stays one shape
            for k in range(1, len(ring)):
                d = ring[k][0] - ring[k - 1][0]
                if abs(d) > 180:
                    ring[k] = (ring[k][0] - 360 * round(d / 360), ring[k][1])
            best = max(best, _label_point(ring))
        area, lon, lat = best
        lon = (lon + 180) % 360 - 180
        out.append([SHORT_COUNTRY.get(name, name), round(lon, 2), round(lat, 2), round(area)])
    return sorted(out, key=lambda r: -r[3])                # largest first: they win label collisions


def safe_json(value):
    """NaN/inf -> None so the page's JSON stays valid."""
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {k: safe_json(v) for k, v in value.items()}
    if isinstance(value, list):
        return [safe_json(v) for v in value]
    return value
