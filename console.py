"""Sentinel Console: one interactive 3D interface for the whole forecast.

Replaces the split between ``index.html`` (where conjunctions happen) and
``simulation.html`` (how objects move) with a single page:

* the full screened catalog moving on a rotating Earth, in real time or
  warped up to an hour per second, across the whole forecast window;
* a timeline of conjunction density you can scrub;
* a linked, filterable conjunction table -- selecting an encounter flies the
  camera to it, draws both orbits and plots their range against time;
* an avoidance-maneuver planner (``web/avoidance.js``): for the selected
  encounter it finds the cheapest single burn that lifts the miss distance to
  a target, shows the post-burn path in 3D, the new range curve and the
  encounter-plane geometry, and lets you tune the burn by hand;
* object search, layer toggles and hover identification.

    python console.py --open
    python console.py --limit 50000 --output docs/console.html
    python console.py --from-db --run 20261209T170441Z --open   # one engine run from PostgreSQL

With ``--from-db`` the page is built from the database: the chosen engine run, its alerts with
collision probability, and the catalog snapshot that run screened (never a newer one). The page
then also carries the dashboard (2028 forecast, encounters per shell, validation results, Pc and
the boids avoidance results) and country borders.

How it stays fast: the page does not hold precomputed frames. It receives the
element sets and propagates them in the browser with satellite.js, a port of
the same Vallado SGP4 code that python-sgp4 wraps, inside a Web Worker. Between
worker updates the GPU extrapolates each object along its velocity with a
Keplerian correction, so 28,000 objects animate smoothly at any time warp.

How you know it is the same physics: the page also embeds python-sgp4
positions for a sample of objects at the window start, re-propagates them in
the browser on load, and shows the largest disagreement in the header.

The conjunctions themselves are not recomputed in the browser. They come from
the engine's ``conjunction_alerts.csv``, exactly as ``main.py`` wrote them.

The page is a single standalone file: three.js, satellite.js and the coastline
data are inlined from ``web/vendor/``, so it works offline with no server.
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import webbrowser
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
from sgp4.api import jday

import config
import console_db
from ingestion import SpaceObject, _read_cache, parse_records
from logger import get_logger

log = get_logger("console")

WEB_DIR = config.BASE_DIR / "web"
VENDOR_DIR = WEB_DIR / "vendor"

# Object classes, in the order the page colours and toggles them.
TYPE_CODES = {"PAYLOAD": 0, "ROCKET BODY": 1, "DEBRIS": 2}
OTHER_TYPE = 3

# Objects re-propagated in the browser to prove it agrees with the engine.
CHECK_SAMPLE = 200

# Geocentric distances the page treats as a real orbit (it hides the rest).
PLAUSIBLE_RADIUS_KM = (6300.0, 100000.0)


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #
def latest_run_summary(log_dir: Path = config.LOG_DIR) -> dict | None:
    """The most recent ``run_summary_*.json``, or None if there has been no run."""
    paths = sorted(log_dir.glob("run_summary_*.json"))
    if not paths:
        return None
    try:
        summary = json.loads(paths[-1].read_text(encoding="utf-8"))
        # the engine's summary does not carry its own id; the file name does
        summary.setdefault("engine_run_id", paths[-1].stem.removeprefix("run_summary_"))
        return summary
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not read %s: %s", paths[-1].name, exc)
        return None


def load_alerts(path: Path, limit: int = 0) -> pd.DataFrame:
    """Read the engine's alert table, closest approach first."""
    if not path.exists():
        raise SystemExit(
            f"No alert file at {path}.\nRun the pipeline first, e.g.:  python main.py --full"
        )
    frame = pd.read_csv(path)
    required = {"tca_utc", "norad_1", "norad_2", "miss_distance_km", "x_km", "y_km", "z_km"}
    missing = required - set(frame.columns)
    if missing:
        raise SystemExit(
            f"{path} is missing columns: {', '.join(sorted(missing))}. "
            "Re-run the pipeline to regenerate it."
        )
    frame = frame.dropna(subset=["x_km", "y_km", "z_km"])
    frame["tca"] = pd.to_datetime(frame["tca_utc"], utc=True, format="ISO8601")
    frame = frame.sort_values("miss_distance_km", kind="stable")
    if limit and len(frame) > limit:
        log.info("Keeping the closest %d of %d encounters (--limit 0 for all).",
                 limit, len(frame))
        frame = frame.head(limit)
    return frame.reset_index(drop=True)


def resolve_window(summary: dict | None, alerts: pd.DataFrame) -> tuple[datetime, float]:
    """Forecast window start and length, from the run summary when possible."""
    start: datetime | None = None
    hours: float | None = None
    if summary:
        hours = summary.get("window_hours")
        if summary.get("window_start_utc"):
            start = datetime.fromisoformat(summary["window_start_utc"])
        elif summary.get("generated_utc") and hours:
            # Older summaries lack the start; the run began roughly one wall
            # clock before it finished.
            start = datetime.fromisoformat(summary["generated_utc"]) - timedelta(
                seconds=summary.get("wall_clock_seconds", 0.0)
            )

    if start is not None and start.tzinfo is None:
        start = start.replace(tzinfo=timezone.utc)

    if not alerts.empty:
        # TCA refinement can move an encounter a few seconds outside the
        # screened window; widen the window just enough to keep it visible.
        first = alerts["tca"].min().to_pydatetime()
        last = alerts["tca"].max().to_pydatetime()
        end = start + timedelta(hours=hours) if start and hours else None
        if start is None or first < start:
            start = first.replace(second=0, microsecond=0)
        if end is None or last > end:
            end = last + timedelta(minutes=1)
        hours = (end - start).total_seconds() / 3600.0

    start = start or datetime.now(timezone.utc)
    hours = float(hours or config.FORECAST_WINDOW_HOURS)
    return start, hours


def load_population(
    start: datetime,
    max_epoch_age_days: float,
    include_deep_space: bool,
    required: set[int],
) -> list[SpaceObject]:
    """The screened population, read from the catalog cache without any network.

    The epoch-age gate is applied relative to the *window start*, not to the
    wall clock, so re-rendering an old run shows the population it screened.
    Every object named in the alert table is kept regardless.
    """
    raw = _read_cache(config.CATALOG_CACHE)
    if not raw:
        raise SystemExit(
            f"No catalog cache at {config.CATALOG_CACHE}.\n"
            "Run the pipeline first, e.g.:  python main.py --full"
        )
    parsed = parse_records(
        raw,
        leo_only=False,
        max_epoch_age_days=0,  # 0 disables the wall-clock gate; applied below
        exclude_deep_space=False,
    )

    kept: list[SpaceObject] = []
    seen: set[int] = set()
    for obj in parsed:
        if obj.norad_id in seen:
            continue
        if obj.norad_id not in required:
            epoch = obj.epoch_datetime
            if epoch is None:
                continue
            if max_epoch_age_days and abs((start - epoch).total_seconds()) / 86400.0 > max_epoch_age_days:
                continue
            if not include_deep_space and obj.is_deep_space:
                continue
            if obj.perigee_altitude_km > config.LEO_ALTITUDE_CEILING_KM:
                continue
        kept.append(obj)
        seen.add(obj.norad_id)

    log.info("Console population: %d objects (%d named in alerts).",
             len(kept), len(required & seen))
    return kept


# --------------------------------------------------------------------------- #
# Payload
# --------------------------------------------------------------------------- #
def objects_payload(objects: list[SpaceObject], owner: list[int] | None = None) -> dict:
    """Column arrays, so the page parses one compact JSON blob."""
    return {
        "owner": owner or [0] * len(objects),
        "norad": [o.norad_id for o in objects],
        "name": [o.name for o in objects],
        "type": [TYPE_CODES.get(o.object_type, OTHER_TYPE) for o in objects],
        "perigee": [round(o.perigee_altitude_km) for o in objects],
        "apogee": [round(o.apogee_altitude_km) for o in objects],
        "l1": [o.tle_line1 for o in objects],
        "l2": [o.tle_line2 for o in objects],
    }


def alerts_payload(alerts: pd.DataFrame, start: datetime) -> dict:
    t = (alerts["tca"] - pd.Timestamp(start)).dt.total_seconds()

    def col(name: str, digits: int, default: float = float("nan")) -> list:
        if name not in alerts:
            return [None] * len(alerts)
        return [None if pd.isna(v) else round(float(v), digits)
                for v in alerts[name].fillna(default)]

    refined = (alerts["refined"].astype(str).str.lower() == "true"
               if "refined" in alerts else pd.Series(False, index=alerts.index))
    return {
        "t": [round(float(v), 2) for v in t],
        "n1": alerts["norad_1"].astype(int).tolist(),
        "n2": alerts["norad_2"].astype(int).tolist(),
        "miss": col("miss_distance_km", 4),
        "vrel": col("relative_speed_km_s", 3),
        "alt": col("altitude_km", 1),
        "x": col("x_km", 2),
        "y": col("y_km", 2),
        "z": col("z_km", 2),
        "refined": [bool(v) for v in refined],
        # collision probability (sigma 1 km), 3 significant digits; None where not computed
        "pc": sig(alerts, "pc"),
        "pcmax": sig(alerts, "pc_max"),
    }


def sig(frame: pd.DataFrame, name: str) -> list:
    if name not in frame:
        return [None] * len(frame)
    return [None if pd.isna(v) else float(f"{float(v):.3g}") for v in frame[name]]


def reference_positions(objects: list[SpaceObject], start: datetime) -> dict:
    """python-sgp4 positions the page re-derives to prove it uses the same physics."""
    jd, fr = jday(start.year, start.month, start.day, start.hour, start.minute,
                  start.second + start.microsecond / 1e6)
    step = max(1, len(objects) // CHECK_SAMPLE)
    index: list[int] = []
    positions: list[list[float]] = []
    for i in range(0, len(objects), step):
        err, r, _ = objects[i].satrec.sgp4(jd, fr)
        # SGP4 can return err == 0 for a degenerate element set that has
        # already "escaped"; such objects are not drawn, so do not compare them.
        if err == 0 and all(math.isfinite(c) for c in r) and \
                PLAUSIBLE_RADIUS_KM[0] < math.hypot(*r) < PLAUSIBLE_RADIUS_KM[1]:
            index.append(i)
            positions.append([round(c, 6) for c in r])
        if len(index) >= CHECK_SAMPLE:
            break
    return {"jd": jd + fr, "index": index, "pos": positions}


def decode_land(path: Path) -> list[list[list[float]]]:
    """Decode the world-atlas TopoJSON land layer into lon/lat rings."""
    topo = json.loads(path.read_text(encoding="utf-8"))
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]

    arcs: list[list[tuple[float, float]]] = []
    for arc in topo["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:  # delta-encoded, quantized
            x += dx
            y += dy
            points.append((round(x * sx + tx, 2), round(y * sy + ty, 2)))
        arcs.append(points)

    def ring(indices: list[int]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in indices:
            pts = arcs[i] if i >= 0 else arcs[~i][::-1]
            out.extend([list(p) for p in (pts if not out else pts[1:])])
        return out

    rings: list[list[list[float]]] = []
    for geom in topo["objects"]["land"]["geometries"]:
        polys = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
        for poly in polys:
            rings.extend(ring(r) for r in poly)
    return rings


def run_meta(summary: dict | None, start: datetime, hours: float,
             n_objects: int, n_alerts_total: int, n_alerts_shown: int) -> dict:
    s = summary or {}
    return {
        "run_id": s.get("engine_run_id"),
        "snapshot_id": s.get("snapshot_id"),
        "screening_speed_km_s": s.get("screening_speed_km_s"),
        "start_ms": int(start.timestamp() * 1000),
        "hours": hours,
        "objects": n_objects,
        "screened_objects": s.get("objects"),
        "state_vectors": s.get("state_vectors"),
        "wall_clock_s": s.get("wall_clock_seconds"),
        "threshold_km": s.get("threshold_km", config.CONJUNCTION_THRESHOLD_KM),
        "step_min": s.get("step_minutes"),
        "encounters_total": s.get("distinct_encounters", n_alerts_total),
        "encounters_shown": n_alerts_shown,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
    }


# --------------------------------------------------------------------------- #
# Page assembly
# --------------------------------------------------------------------------- #
def _script_safe(text: str) -> str:
    """Make text safe to inline in a <script> element."""
    return text.replace("</", "<\\/")


def build_page(data: dict) -> str:
    template = (WEB_DIR / "console.html").read_text(encoding="utf-8")
    replacements = {
        "/*__THREE__*/": _script_safe((VENDOR_DIR / "three.min.js").read_text(encoding="utf-8")),
        "/*__SATELLITE__*/": _script_safe((VENDOR_DIR / "satellite.min.js").read_text(encoding="utf-8")),
        "/*__AVOIDANCE__*/": _script_safe((WEB_DIR / "avoidance.js").read_text(encoding="utf-8")),
        # boids avoidance layer (analysis/boids + web/boids.js); the page hides the layer without it
        "/*__BOIDS__*/": _script_safe((WEB_DIR / "boids.js").read_text(encoding="utf-8"))
        if (WEB_DIR / "boids.js").exists() else "window.Boids = null;",
        "/*__DASH__*/": _script_safe((WEB_DIR / "dashboard.js").read_text(encoding="utf-8")),
        "/*__APP__*/": _script_safe((WEB_DIR / "console.js").read_text(encoding="utf-8")),
        "/*__DATA__*/": "window.SENTINEL = " + _script_safe(
            json.dumps(data, separators=(",", ":"), allow_nan=False)
        ) + ";",
    }
    for marker, value in replacements.items():
        if marker not in template:
            raise RuntimeError(f"Template is missing {marker}")
        template = template.replace(marker, value)
    return template


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Build the interactive 3D Sentinel Console (console.html)."
    )
    parser.add_argument("--alerts", default="conjunction_alerts.csv",
                        help="Alert table written by main.py (default: conjunction_alerts.csv).")
    parser.add_argument("--summary", default=None,
                        help="Run summary JSON (default: the latest in logs/).")
    parser.add_argument("--limit", type=int, default=25000,
                        help="Closest encounters to include (default: 25000; 0 for all).")
    parser.add_argument("--max-epoch-age", type=float, default=None,
                        help="Epoch-age gate in days, relative to the window start "
                             "(default: the run's own setting; 0 disables).")
    parser.add_argument("--include-deep-space", action="store_true",
                        help="Also show objects SGP4 classes as deep-space.")
    parser.add_argument("--output", default="console.html",
                        help="Output page (default: console.html).")
    parser.add_argument("--open", action="store_true", help="Open the page when done.")
    parser.add_argument("--from-db", action="store_true",
                        help="Build from the PostgreSQL database (pipeline/pg) instead of the CSV and cache.")
    parser.add_argument("--run", default=None,
                        help="Engine run id for --from-db (default: the latest run in the database).")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    con = console_db.connect() if args.from_db else None
    if con is not None:
        summary = console_db.load_run(con, args.run)
        alerts = console_db.load_alerts(con, summary)
        log.info("Engine run %s on snapshot %s (from PostgreSQL).", summary["engine_run_id"], summary["snapshot_id"])
    else:
        summary = (json.loads(Path(args.summary).read_text(encoding="utf-8"))
                   if args.summary else latest_run_summary())
        alerts = load_alerts(Path(args.alerts), limit=0)
    alerts_all_count = len(alerts)
    alerts_full = alerts  # the dashboard counts every encounter, not only those drawn
    if args.limit and len(alerts) > args.limit:
        log.info("Keeping the closest %d of %d encounters (--limit 0 for all).",
                 args.limit, alerts_all_count)
        alerts = alerts.head(args.limit)

    start, hours = resolve_window(summary, alerts)
    log.info("Window: %s + %.1f h", start.strftime("%Y-%m-%d %H:%M:%SZ"), hours)

    max_age = args.max_epoch_age
    if max_age is None:
        max_age = (summary or {}).get("max_epoch_age_days", config.MAX_EPOCH_AGE_DAYS)

    required = set(alerts["norad_1"].astype(int)) | set(alerts["norad_2"].astype(int))
    owner_code: dict[int, str | None] = {}
    if con is not None:
        # the snapshot this run screened, with each object's element set at that time
        records = console_db.load_population(con, summary, required)
        owner_code = {r["NORAD_CAT_ID"]: r["COUNTRY_CODE"] for r in records}
        objects = parse_records(records, leo_only=False, max_epoch_age_days=0, exclude_deep_space=False)
    else:
        objects = load_population(start, max_age, args.include_deep_space, required)
    if not objects:
        raise SystemExit(
            "No objects survived the epoch-age gate for this window. "
            "Try --max-epoch-age 0."
        )

    # Encounters whose objects are missing from the cache cannot be animated.
    known = {o.norad_id for o in objects}
    usable = alerts["norad_1"].astype(int).isin(known) & alerts["norad_2"].astype(int).isin(known)
    if not usable.all():
        log.warning("Dropping %d encounters whose objects are not in the catalog cache.",
                    int((~usable).sum()))
        alerts = alerts[usable].reset_index(drop=True)

    owner, owners = None, None
    if con is not None:
        owner, owners = console_db.owners_payload(con, [owner_code.get(o.norad_id) for o in objects])
    snapshot = (summary or {}).get("snapshot_id") or start.strftime("%Y%m%d")
    # Rates per day and per hour use the window the engine screened. `hours` above is that window
    # widened by a few seconds so that every refined TCA stays on the timeline.
    screened_hours = float((summary or {}).get("window_hours") or hours)
    # The hourly bins start where the engine's window started. `start` above is moved back to the
    # whole minute before the first refined TCA, so bins counted from it would not be the screened hours.
    screened_start = start
    if (summary or {}).get("window_start_utc"):
        screened_start = datetime.fromisoformat(summary["window_start_utc"])
        if screened_start.tzinfo is None:
            screened_start = screened_start.replace(tzinfo=timezone.utc)
    dash = {
        "shells": console_db.shells(alerts_full, [(o.perigee_altitude_km + o.apogee_altitude_km) / 2 for o in objects], screened_hours),
        "overview": console_db.overview(console_db.with_object_columns(alerts_full, objects), screened_start, screened_hours,
                                        (summary or {}).get("threshold_km", config.CONJUNCTION_THRESHOLD_KM)),
        "forecast": console_db.forecast(snapshot),
        "boids": console_db.boids(snapshot),
        "validation": console_db.validation(con, summary["engine_run_id"]) if con is not None else None,
        "pc": console_db.pc_summary(con, summary["engine_run_id"]) if con is not None else None,
        "owners": owners,
    }
    borders = VENDOR_DIR / "countries-110m.json"
    data = {
        "meta": run_meta(summary, start, hours, len(objects), alerts_all_count, len(alerts)),
        "objects": objects_payload(objects, owner),
        "alerts": alerts_payload(alerts, start),
        "check": reference_positions(objects, start),
        "land": decode_land(VENDOR_DIR / "land-110m.json"),
        "borders": console_db.decode_borders(borders) if borders.exists() else [],
        "countries": console_db.country_labels(borders) if borders.exists() else [],
        "dash": console_db.safe_json(dash),
    }
    if con is not None:
        con.close()

    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(build_page(data), encoding="utf-8")
    log.info("Sentinel Console -> %s (%.1f MB, %d objects, %d encounters)",
             out, out.stat().st_size / 1e6, len(objects), len(alerts))

    if args.open:
        webbrowser.open(out.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
