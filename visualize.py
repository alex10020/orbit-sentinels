"""Static 3D encounter map: where the flagged close approaches happen.

Reads ``conjunction_alerts.csv`` and writes a standalone ``index.html`` that
needs no server and no network:

* a Plotly globe with every plotted encounter at its position at closest
  approach, either above the ground point it passed over or in the inertial
  frame the engine works in;
* companion charts the 3D view cannot show well: encounters by latitude, by
  altitude, by latitude and altitude together, and by longitude in both frames.

    python visualize.py
    python visualize.py --limit 20000 --output docs/index.html
    python visualize.py --color-by altitude_km

Frames. The engine stores positions in TEME, the inertial frame SGP4 uses, so
Earth turns underneath them. To draw coastlines honestly each encounter is
rotated about the pole by the Greenwich sidereal angle at its own time of
closest approach, which puts it above the ground point it actually passed over.
The inertial view is still one click away, and is drawn without coastlines.

A note on point count: a full 72-hour screen produces well over 100,000
encounters, and handing all of them to a browser makes a slow page. The default
plots the closest ``--limit`` encounters and says so on the page. The charts
always use every encounter in the file.
"""
from __future__ import annotations

import argparse
import html
import json
import math
import sys
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

BASE_DIR = Path(__file__).resolve().parent
EARTH_RADIUS_KM = 6378.137
SIDEREAL_DAY_HOURS = 23.9344696

LAND_FILE = BASE_DIR / "web" / "vendor" / "land-110m.json"
DEFAULT_CATALOG = BASE_DIR / "data" / "latest_catalog.json"
LOG_DIR = BASE_DIR / "logs"

LAT_BAND_DEG = 2            # latitude chart and heat map: degrees per band
SHELL_KM = 25               # altitude shells, the same width the dashboard uses
SECTOR_DEG = 15             # longitude chart: degrees per sector
CLOSEST_LISTED = 10         # ringed on the globe and listed in the table
LAND_GRID_DEG = 1.0         # resolution of the land shading on the globe
MIN_PER_BIN = 100           # mean encounters per bin before a chart's pattern is put in words
WINDOW_SLACK_S = 300        # refined times may fall this far outside the screening window

COLOR_CHOICES = ["miss_distance_km", "relative_speed_km_s", "altitude_km"]

# Space-Track's sharing policy allows basic SSA data (element sets, SATCAT, decay
# data) and analysis based on it to be shared only with a citation of the source.
SOURCE_LINE = "Orbital data: U.S. Space Command, via Space-Track.org"


# --------------------------------------------------------------------------- #
# Inputs
# --------------------------------------------------------------------------- #
def load_alerts(path: Path) -> tuple[pd.DataFrame, int, list[str]]:
    """Load the alert CSV, failing with a useful message rather than a stack.

    Returns the usable rows, the number of rows in the file, and notes about any
    rows that had to be left out.
    """
    if not path.exists():
        raise SystemExit(
            f"No alert file at {path}.\n"
            "Run the pipeline first, e.g.:  python main.py --full"
        )

    try:
        frame = pd.read_csv(path)
    except pd.errors.EmptyDataError:
        raise SystemExit(
            f"{path} is empty: it has no header row. Re-run the pipeline to write it again."
        ) from None
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise SystemExit(f"{path} could not be read as a CSV file: {exc}") from None
    if frame.empty:
        raise SystemExit(
            f"{path} contains no conjunctions. Nothing to plot.\n"
            "Try a longer window or a wider threshold, e.g.:  "
            "python main.py --full --threshold 10"
        )

    required = {"x_km", "y_km", "z_km", "miss_distance_km"}
    missing = required - set(frame.columns)
    if missing:
        raise SystemExit(
            f"{path} is missing required columns: {', '.join(sorted(missing))}.\n"
            "It was probably written by an older build; re-run the pipeline."
        )

    rows_in_file = len(frame)
    notes: list[str] = []
    for column in ("x_km", "y_km", "z_km", "miss_distance_km", "relative_speed_km_s", "altitude_km"):
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")

    # Rows without a position cannot be placed in 3D.
    usable = frame[["x_km", "y_km", "z_km", "miss_distance_km"]].notna().all(axis=1)
    usable &= (frame[["x_km", "y_km", "z_km"]] ** 2).sum(axis=1) > 0
    if not usable.all():
        dropped = int((~usable).sum())
        notes.append(
            f"{count(dropped, 'row')} of {rows_in_file:,} in {path.name} had no usable position "
            f"or miss distance and {'is' if dropped == 1 else 'are'} left out."
        )
    frame = frame[usable]
    if frame.empty:
        raise SystemExit(f"{path} has no rows with usable coordinates.")
    return frame.reset_index(drop=True), rows_in_file, notes


def load_run_summary(
    path: Path | None, rows_in_file: int, tca_range: tuple[float, float] | None,
) -> dict | None:
    """The engine's run summary, but only if it describes this alert file.

    With no path, every ``logs/run_summary_*.json`` is tried, newest first. A
    summary describes the file when its encounter count equals the file's row
    count and its window contains the file's times of closest approach. Anything
    else belongs to another run, so it is ignored and the page falls back to
    what the CSV says. Only the window, threshold and object count are read.
    """
    if path is not None:
        if not path.exists():
            print(f"Note: no run summary at {path}; the header shows what the CSV alone can tell.")
            return None
        candidates = [path]
    else:
        candidates = sorted(LOG_DIR.glob("run_summary_*.json"), reverse=True)
        if not candidates:
            print(f"Note: no run summary in {LOG_DIR}; the header shows what the CSV alone can tell.")
            return None

    why: list[str] = []
    for candidate in candidates:
        try:
            summary = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            why.append(f"{candidate.name} could not be read")
            continue
        if not isinstance(summary, dict) or summary.get("distinct_encounters") != rows_in_file:
            found = summary.get("distinct_encounters") if isinstance(summary, dict) else None
            found = count(found, "encounter") if isinstance(found, int) else "an unknown number of encounters"
            why.append(f"{candidate.name} counts {found}, the alert file has {count(rows_in_file, 'row')}")
            continue
        hours = summary.get("window_hours")
        if not isinstance(hours, (int, float)) or isinstance(hours, bool) or hours <= 0:
            hours = None
        try:
            start = datetime.fromisoformat(summary["window_start_utc"])
            if start.tzinfo is None:
                start = start.replace(tzinfo=timezone.utc)
            start = start.astimezone(timezone.utc)
        except (KeyError, TypeError, ValueError):
            start = None
        if tca_range and start and hours:
            opens = start.timestamp() - WINDOW_SLACK_S
            closes = start.timestamp() + hours * 3600.0 + WINDOW_SLACK_S
            if tca_range[0] < opens or tca_range[1] > closes:
                why.append(f"the window in {candidate.name} does not contain the file's encounter times")
                continue
        return {
            "run_id": candidate.stem.removeprefix("run_summary_"),
            "window_start": start,
            "window_hours": hours,
            "threshold_km": summary.get("threshold_km"),
            "objects": summary.get("objects"),
        }
    if path is not None:
        print(f"Note: the run summary is not used: {why[0]}. "
              "The header shows what the CSV alone can tell.")
    else:
        print(f"Note: none of the {count(len(candidates), 'run summary').replace('summarys', 'summaries')} "
              f"in {LOG_DIR} describes this alert file ({count(rows_in_file, 'row')}). "
              "The header shows what the CSV alone can tell.")
    return None


def load_inclinations(path: Path) -> pd.Series | None:
    """Inclination in degrees per NORAD id from the cached catalogue, if present."""
    without = "the page is built without the turning latitudes of the orbit families."
    if not path.exists():
        print(f"Note: no catalogue at {path}; {without}")
        return None
    try:
        records = json.loads(path.read_text(encoding="utf-8"))
        table = pd.DataFrame(records)[["NORAD_CAT_ID", "INCLINATION"]]
        table = table.astype({"NORAD_CAT_ID": "int64", "INCLINATION": "float64"})
    except (OSError, ValueError, KeyError, TypeError):
        print(f"Note: {path} could not be read as a catalogue; {without}")
        return None
    return table.drop_duplicates("NORAD_CAT_ID").set_index("NORAD_CAT_ID")["INCLINATION"]


# --------------------------------------------------------------------------- #
# Geometry
# --------------------------------------------------------------------------- #
def gmst_rad(unix_seconds: np.ndarray) -> np.ndarray:
    """Greenwich mean sidereal time (IAU 1982) in radians.

    This is the angle between SGP4's TEME x axis and the Greenwich meridian, the
    same quantity ``sgp4``'s ``gstime`` and the console's globe use. UTC stands
    in for UT1; the two differ by under a second, about 0.004 degrees.
    """
    jd = np.asarray(unix_seconds, dtype="float64") / 86400.0 + 2440587.5
    t = (jd - 2451545.0) / 36525.0
    seconds = (
        -6.2e-6 * t**3 + 0.093104 * t**2
        + (876600.0 * 3600.0 + 8640184.812866) * t + 67310.54841
    )
    return np.radians(seconds / 240.0) % (2.0 * np.pi)


def enrich(frame: pd.DataFrame) -> tuple[pd.DataFrame, list[str]]:
    """Add the derived columns the page needs. Missing inputs give missing outputs.

    Returns the frame and notes about rows that were left out or filled in.
    """
    out = frame.copy()
    notes: list[str] = []

    # Times first: a row whose time cannot be read cannot be put over the ground,
    # so it is left out rather than costing every other row its ground position.
    when = None
    if "tca_utc" in out.columns:
        when = pd.to_datetime(out["tca_utc"], utc=True, errors="coerce", format="ISO8601")
        if when.isna().all():
            when = pd.to_datetime(out["tca_utc"], utc=True, errors="coerce")
        unreadable = when.isna()
        if unreadable.all():
            notes.append(
                "No row has a readable time of closest approach, so only the inertial frame is drawn."
            )
            when = None
        elif unreadable.any():
            dropped = int(unreadable.sum())
            notes.append(
                f"{count(dropped, 'row')} of {len(out):,} had no readable time of closest "
                f"approach and {'is' if dropped == 1 else 'are'} left out."
            )
            out, when = out[~unreadable].reset_index(drop=True), when[~unreadable].reset_index(drop=True)

    x, y, z = (out[c].to_numpy("float64") for c in ("x_km", "y_km", "z_km"))
    radius = np.sqrt(x * x + y * y + z * z)

    # Geocentric latitude: the same in the inertial and the Earth-fixed frame,
    # because the two differ only by a turn about the pole.
    out["lat_deg"] = np.degrees(np.arcsin(np.clip(z / radius, -1.0, 1.0)))
    out["ra_deg"] = np.degrees(np.arctan2(y, x))
    # Altitude is the engine's own definition: geocentric radius minus Earth's radius.
    from_position = radius - EARTH_RADIUS_KM
    if "altitude_km" not in out.columns:
        out["altitude_km"] = from_position
    elif out["altitude_km"].isna().any():
        gaps = out["altitude_km"].isna().to_numpy()
        notes.append(
            f"{count(int(gaps.sum()), 'row')} had no altitude; it was computed from the position "
            f"(distance from Earth's centre minus {EARTH_RADIUS_KM:,.3f} km)."
        )
        out["altitude_km"] = np.where(gaps, from_position, out["altitude_km"].to_numpy("float64"))

    if when is not None:
        unix = (when - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds().to_numpy()
        angle = gmst_rad(unix)
        cos_g, sin_g = np.cos(angle), np.sin(angle)
        out["unix_s"] = unix
        out["xe_km"] = cos_g * x + sin_g * y          # TEME -> Earth-fixed: turn by GMST
        out["ye_km"] = -sin_g * x + cos_g * y
        out["lon_deg"] = np.degrees(np.arctan2(out["ye_km"], out["xe_km"]))

    if {"name_1", "name_2"} <= set(out.columns):
        starlink_1 = out["name_1"].astype(str).str.upper().str.startswith("STARLINK")
        starlink_2 = out["name_2"].astype(str).str.upper().str.startswith("STARLINK")
        out["both_starlink"] = starlink_1 & starlink_2
    return out, notes


def decode_land(path: Path) -> list[list[tuple[float, float]]]:
    """Decode the world-atlas TopoJSON land layer into lon/lat rings.

    Same logic as ``console.decode_land``; repeated here so this script keeps
    working without the console's database and ingestion imports.
    """
    topo = json.loads(path.read_text(encoding="utf-8"))
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]

    arcs: list[list[tuple[float, float]]] = []
    for arc in topo["arcs"]:
        px = py = 0
        points = []
        for dx, dy in arc:  # delta-encoded, quantized
            px += dx
            py += dy
            points.append((round(px * sx + tx, 2), round(py * sy + ty, 2)))
        arcs.append(points)

    def ring(indices: list[int]) -> list[tuple[float, float]]:
        out: list[tuple[float, float]] = []
        for i in indices:
            pts = arcs[i] if i >= 0 else arcs[~i][::-1]
            out.extend(pts if not out else pts[1:])
        return out

    rings: list[list[tuple[float, float]]] = []
    for geom in topo["objects"]["land"]["geometries"]:
        polys = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
        for poly in polys:
            rings.extend(ring(r) for r in poly)
    return rings


def land_mask(rings: list[list[tuple[float, float]]], step: float) -> np.ndarray:
    """Rasterise the land rings onto a lon/lat grid (even-odd fill).

    The outlines are not cut at the antimeridian: a ring that crosses it jumps
    from +180 to -180 (Eurasia, Fiji, Wrangel Island), and Antarctica's ring goes
    once round the pole. Each ring's longitudes are therefore made continuous
    first. A ring that comes back to its starting longitude is filled along
    lines of latitude; a ring that goes round the pole is filled along
    meridians, from the pole it encloses up to the ring.
    """
    ncol, nrow = int(round(360 / step)), int(round(180 / step))
    xc = -180.0 + (np.arange(ncol) + 0.5) * step
    yc = -90.0 + (np.arange(nrow) + 0.5) * step
    mask = np.zeros((nrow, ncol), dtype=bool)
    for ring in rings:
        pts = np.asarray(ring, dtype="float64")
        if len(pts) < 3:
            continue
        if not np.array_equal(pts[0], pts[-1]):
            pts = np.vstack([pts, pts[:1]])
        jump = np.diff(pts[:, 0])
        jump -= 360.0 * np.round(jump / 360.0)             # the short way round
        x = pts[0, 0] + np.concatenate([[0.0], np.cumsum(jump)])
        y = pts[:, 1]
        x0, y0, x1, y1 = x[:-1], y[:-1], x[1:], y[1:]

        if abs(x[-1] - x[0]) < 180.0:                      # an ordinary closed outline
            for row in np.nonzero((yc >= y.min()) & (yc <= y.max()))[0]:
                at = yc[row]
                cross = (y0 <= at) != (y1 <= at)
                if not cross.any():
                    continue
                xs = np.sort(
                    x0[cross] + (at - y0[cross]) * (x1[cross] - x0[cross]) / (y1[cross] - y0[cross])
                )
                for turn in (-360.0, 0.0, 360.0):          # the outline may lie past +/-180
                    mask[row] ^= (np.searchsorted(xs, xc + turn) % 2) == 1
        else:                                              # goes round a pole
            south = y.mean() < 0
            for col in range(ncol):
                ys = []
                for turn in (-360.0, 0.0, 360.0):
                    at = xc[col] + turn
                    cross = (x0 <= at) != (x1 <= at)
                    if cross.any():
                        ys.append(y0[cross] + (at - x0[cross]) * (y1[cross] - y0[cross])
                                  / (x1[cross] - x0[cross]))
                if not ys:
                    continue
                ys = np.sort(np.concatenate(ys))
                between = np.searchsorted(ys, yc)          # crossings south of each cell
                if not south:
                    between = len(ys) - between            # crossings north of each cell
                mask[:, col] ^= (between % 2) == 0
    return mask


# --------------------------------------------------------------------------- #
# Wording helpers
# --------------------------------------------------------------------------- #
def lat_band_label(lo: float, hi: float) -> str:
    """'52–54° N' for a band given by its southern and northern edge."""
    if lo >= 0:
        return f"{lo:g}–{hi:g}° N"
    if hi <= 0:
        return f"{-hi:g}–{-lo:g}° S"
    return f"{-lo:g}° S–{hi:g}° N"


def pct(part: float, whole: float, digits: int = 1) -> str:
    return f"{100.0 * part / whole:.{digits}f}%" if whole else "0%"


def share_text(part: float, whole: float, digits: int = 0) -> str:
    """A share for a sentence: 'all' when nothing is left out, never '100%' for less than all."""
    if whole and part == whole:
        return "all"
    text = pct(part, whole, digits)
    if text.startswith("100"):
        return "over 99%" if digits == 0 else f"over 99.{'9' * digits}%"
    return text


def count(n: int, noun: str) -> str:
    """'1 encounter', '2,345 encounters'."""
    return f"{n:,} {noun}{'' if n == 1 else 's'}"


def span_text(hours: float) -> str:
    """A length of time for a header tile: minutes under two hours, then hours."""
    if hours < 2:
        return f"{hours * 60:.0f} min"
    return f"{hours:.1f} h" if hours < 10 else f"{hours:.0f} h"


def family_range(family: dict) -> str:
    """'53–54°' for an inclination family."""
    return f"{family['lo']}–{family['hi']}°"


def family_turning_in(lo: float, hi: float, families: list[dict]) -> dict | None:
    """The inclination family that turns back in, or within one band beyond, a latitude band."""
    outer = max(abs(lo), abs(hi))
    return next(
        (f for f in families if outer - LAT_BAND_DEG <= f["turn_lat"] <= outer + LAT_BAND_DEG), None,
    )


def involves_family(frame: pd.DataFrame, rows: np.ndarray, family: dict,
                    inclinations: pd.Series) -> float:
    """Share of the selected encounters in which at least one object is in the family."""
    inc_1 = frame.loc[rows, "norad_1"].map(inclinations)
    inc_2 = frame.loc[rows, "norad_2"].map(inclinations)
    return float((
        inc_1.between(family["lo"], family["hi"], inclusive="left")
        | inc_2.between(family["lo"], family["hi"], inclusive="left")
    ).mean())


def ceil_to(value: float, digits: int) -> float:
    scale = 10 ** digits
    return math.ceil(value * scale - 1e-9) / scale


# --------------------------------------------------------------------------- #
# Statistics over every encounter in the file
# --------------------------------------------------------------------------- #
def orbit_families(frame: pd.DataFrame, inclinations: pd.Series | None) -> list[dict]:
    """The inclinations most of the encountering objects share, from the catalogue.

    Objects are binned by whole degree of inclination, counting an object once
    for every encounter it is in. The busiest bin, with a neighbour when that is
    at least a quarter as busy, forms a family; up to four families that each
    take part in at least 5% of encounters are returned. ``turn_lat`` is the
    highest latitude an orbit of that inclination reaches. ``objects`` counts the
    family's distinct objects that appear in an encounter, and ``name_share`` is
    the share of those objects (each counted once) that carry the commonest name.
    """
    if inclinations is None or not {"norad_1", "norad_2"} <= set(frame.columns):
        return []
    if len(frame) < MIN_PER_BIN:       # too few encounters to speak of families
        return []
    inc_1 = frame["norad_1"].map(inclinations)
    inc_2 = frame["norad_2"].map(inclinations)
    known = inc_1.notna() & inc_2.notna()
    if known.mean() < 0.99:        # the catalogue does not match this alert file
        return []
    inc_1, inc_2 = inc_1[known], inc_2[known]
    both = pd.concat([inc_1, inc_2])
    ids = pd.concat([frame.loc[known, "norad_1"], frame.loc[known, "norad_2"]]).to_numpy()
    names = (
        pd.concat([frame.loc[known, "name_1"], frame.loc[known, "name_2"]]).astype(str).to_numpy()
        if {"name_1", "name_2"} <= set(frame.columns) else None
    )
    counts = np.bincount(np.floor(both).astype(int).clip(0, 179), minlength=180)
    used = np.zeros(180, dtype=bool)
    families: list[dict] = []
    for peak in np.argsort(counts)[::-1]:
        if len(families) >= 4 or counts[peak] == 0:
            break
        if used[peak]:
            continue
        lo = hi = int(peak)
        while lo > 0 and not used[lo - 1] and counts[lo - 1] >= 0.25 * counts[peak]:
            lo -= 1
        while hi < 179 and not used[hi + 1] and counts[hi + 1] >= 0.25 * counts[peak]:
            hi += 1
        used[max(lo - 1, 0):min(hi + 2, 180)] = True
        in_1 = (inc_1 >= lo) & (inc_1 < hi + 1)
        in_2 = (inc_2 >= lo) & (inc_2 < hi + 1)
        share = float((in_1 | in_2).mean())
        if share < 0.05:
            continue
        member = ((both >= lo) & (both < hi + 1)).to_numpy()
        inclination = float(both[member].median())
        family = {
            "lo": lo, "hi": hi + 1,
            "inc": round(inclination, 1),
            "turn_lat": round(inclination if inclination <= 90 else 180 - inclination, 1),
            "encounter_share": share,
            "objects": int(pd.unique(ids[member]).size),
            "name": None,
            "name_share": None,
        }
        if names is not None:
            # One row per object, so an object in many encounters counts once.
            objects = pd.DataFrame({"id": ids[member], "name": names[member]}).drop_duplicates("id")
            prefix = objects["name"].str.split("-").str[0].str.split(" ").str[0]
            top = prefix.value_counts()
            family["name"] = str(top.index[0])
            family["name_share"] = float(top.iloc[0] / len(objects))
        families.append(family)
    return families


def split_counts(values: np.ndarray, edges: np.ndarray, flag: np.ndarray | None):
    """Histogram, split into Starlink x Starlink and other pairs when known."""
    total = np.histogram(values, bins=edges)[0]
    if flag is None:
        return total, None, None
    starlink = np.histogram(values[flag], bins=edges)[0]
    return total, starlink, total - starlink


def latitude_profile(
    frame: pd.DataFrame, families: list[dict], inclinations: pd.Series | None = None,
) -> dict:
    lat = frame["lat_deg"].to_numpy()
    flag = frame["both_starlink"].to_numpy() if "both_starlink" in frame.columns else None
    edges = np.arange(-90, 90 + LAT_BAND_DEG, LAT_BAND_DEG)
    total, starlink, other = split_counts(lat, edges, flag)
    n = len(frame)
    # A band's share of the sphere's surface, which an even spread would follow.
    area = (np.sin(np.radians(edges[1:])) - np.sin(np.radians(edges[:-1]))) / 2.0
    even = n * area

    # Patterns are put in words only when the bands hold enough encounters to show one.
    enough = n >= MIN_PER_BIN * len(total)
    top = int(np.argmax(total))
    lo, hi = float(edges[top]), float(edges[top + 1])
    caption = (
        f"Busiest {LAT_BAND_DEG}° band: {lat_band_label(lo, hi)}, "
        f"<b>{total[top]:,}</b> {'encounter' if total[top] == 1 else 'encounters'}"
    )
    if enough:
        caption += f", {total[top] / even[top]:.1f} times its share of the globe's surface"
    family = family_turning_in(lo, hi, families) if enough else None
    lift = 0.0
    if family:
        in_family = involves_family(frame, (lat >= lo) & (lat < hi), family, inclinations)
        lift = in_family / family["encounter_share"]
        turns_back = (
            "which turns back there" if family["turn_lat"] <= max(abs(lo), abs(hi))
            else f"which turns back just beyond it, at {family['turn_lat']:g}°"
        )
        caption += (
            f"; <b>{share_text(in_family, 1)}</b> of them involve an object inclined "
            f"{family_range(family)}, {turns_back} "
            f"({pct(family['encounter_share'], 1, 0)} of all encounters do)"
        )
    caption += "."

    # Is there a local peak at, or one band below, each family's turning latitude?
    peaks = lines = 0
    for f in families:
        for sign in (1, -1):
            at = int(np.clip(np.searchsorted(edges, sign * f["turn_lat"], side="right") - 1,
                             0, len(total) - 1))
            below = at - sign                       # one band towards the equator
            if not 0 <= below < len(total):
                continue
            pair = sorted((at, below))
            best = max(total[at], total[below])
            neighbours = [total[i] for i in (pair[0] - 1, pair[1] + 1) if 0 <= i < len(total)]
            lines += 1
            peaks += int(all(best > v for v in neighbours))
    if lines and enough:
        which = f"all {lines}" if peaks == lines else f"{peaks} of the {lines}"
        caption += f" Counts peak at or just below {which} dashed lines."
        if peaks >= 0.75 * lines and lift >= 1.3:
            caption += (
                " A likely cause: an orbit changes latitude slowly near its turning latitude, "
                "so its objects linger there."
            )
    return {
        "edges": edges.tolist(),
        "total": total.tolist(),
        "starlink": None if starlink is None else starlink.tolist(),
        "other": None if other is None else other.tolist(),
        "even": np.round(even, 1).tolist(),
        "caption": caption,
    }


def altitude_profile(frame: pd.DataFrame) -> dict:
    alt = frame["altitude_km"].to_numpy()
    flag = frame["both_starlink"].to_numpy() if "both_starlink" in frame.columns else None
    n = len(frame)
    lo_edge = math.floor(alt.min() / SHELL_KM) * SHELL_KM
    hi_edge = math.ceil((alt.max() + 1e-9) / SHELL_KM) * SHELL_KM
    edges = np.arange(lo_edge, hi_edge + SHELL_KM, SHELL_KM)
    total, starlink, other = split_counts(alt, edges, flag)

    # Show the shells that hold all but the thinnest 0.1% at each end.
    cum = np.cumsum(total)
    first = int(np.searchsorted(cum, 0.001 * n, side="right"))
    last = int(np.searchsorted(cum, 0.999 * n, side="left"))
    first, last = max(first, 0), min(last, len(total) - 1)
    below, above = int(total[:first].sum()), int(total[last + 1:].sum())

    top = int(np.argmax(total))
    caption = (
        f"Busiest {SHELL_KM} km shell: {edges[top]:,.0f}–{edges[top + 1]:,.0f} km, "
        f"<b>{total[top]:,}</b> {'encounter' if total[top] == 1 else 'encounters'}"
    )
    if n > 1:
        caption += (" (every encounter in the file)" if total[top] == n
                    else f" ({pct(total[top], n)} of all)")
    if starlink is not None and starlink.sum() > 0:
        if total[top] == 1:
            caption += ", a Starlink × Starlink pair." if starlink[top] == 1 else "."
        else:
            caption += f", {share_text(starlink[top], total[top])} of them Starlink × Starlink."
        ceiling = int(np.nonzero(starlink)[0].max())          # highest shell with any
        if ceiling < len(total) - 1 and other[ceiling + 1:].sum() > 0:
            upper = ceiling + 1 + int(np.argmax(other[ceiling + 1:]))
            n_above = int(other[ceiling + 1:].sum())
            caption += (
                f" Above {edges[ceiling + 1]:,.0f} km there is no Starlink × Starlink encounter; "
                f"the <b>{n_above:,}</b> {'encounter' if n_above == 1 else 'encounters'} there "
                f"({pct(n_above, n)}) peak in the {edges[upper]:,.0f}–{edges[upper + 1]:,.0f} km "
                f"shell ({other[upper]:,})."
            )
    else:
        caption += "."
    if n >= 4:
        half_lo, half_hi = np.percentile(alt, [25, 75])
        caption += f" Half of all encounters lie between {half_lo:,.0f} and {half_hi:,.0f} km."

    off_scale = []
    if below:
        off_scale.append(f"{below:,} lower")
    if above:
        off_scale.append(f"{above:,} higher")
    return {
        "edges": edges[first:last + 2].tolist(),
        "total": total[first:last + 1].tolist(),
        "starlink": None if starlink is None else starlink[first:last + 1].tolist(),
        "other": None if other is None else other[first:last + 1].tolist(),
        "off_scale": (" and ".join(off_scale) + " are off the scale") if off_scale else "",
        "caption": caption,
    }


def lat_alt_grid(
    frame: pd.DataFrame, alt_edges: list[float], families: list[dict],
    inclinations: pd.Series | None = None,
) -> dict:
    lat_edges = np.arange(-90, 90 + LAT_BAND_DEG, LAT_BAND_DEG)
    alt_edges_np = np.asarray(alt_edges, dtype="float64")
    lat, alt = frame["lat_deg"].to_numpy(), frame["altitude_km"].to_numpy()
    grid, _, _ = np.histogram2d(alt, lat, bins=[alt_edges_np, lat_edges])
    grid = grid.astype(int)
    row, col = np.unravel_index(int(np.argmax(grid)), grid.shape)
    filled = int((grid > 0).sum())
    lat_lo, lat_hi = float(lat_edges[col]), float(lat_edges[col + 1])
    alt_lo, alt_hi = float(alt_edges_np[row]), float(alt_edges_np[row + 1])
    fullest = int(grid[row, col])
    caption = (
        f"Each cell is {LAT_BAND_DEG}° of latitude by {SHELL_KM} km of altitude. The fullest, "
        f"{lat_band_label(lat_lo, lat_hi)} at {alt_lo:,.0f}–{alt_hi:,.0f} km, holds "
        f"<b>{fullest:,}</b> {'encounter' if fullest == 1 else 'encounters'}"
    )
    # The same half-open cell np.histogram2d counted, so the shares below match the count.
    in_cell = (lat >= lat_lo) & (lat < lat_hi) & (alt >= alt_lo) & (alt < alt_hi)
    counted = int(in_cell.sum()) == fullest
    if counted and "both_starlink" in frame.columns and frame["both_starlink"].any():
        share = float(frame.loc[in_cell, "both_starlink"].mean())
        if fullest == 1:
            caption += ", a Starlink × Starlink pair" if share == 1.0 else ""
        else:
            caption += f", {share_text(share, 1)} of them Starlink × Starlink"
    if filled == 1:
        caption += "; no other cell is occupied."
    else:
        caption += (
            f"; {share_text((grid[grid > 0] < 10).sum(), filled)} of the {filled:,} occupied "
            "cells hold fewer than ten."
        )
    family = family_turning_in(lat_lo, lat_hi, families) if counted and fullest >= MIN_PER_BIN else None
    if family:
        in_family = involves_family(frame, in_cell, family, inclinations)
        caption += (
            f" <b>{share_text(in_family, 1)}</b> of the fullest cell's encounters involve an object "
            f"inclined {family_range(family)}, the family that turns back at this latitude"
        )
        if family["name"] and family["name_share"] >= 0.5:
            share = family["name_share"]
            caption += (
                f"; {share_text(share, 1, 1 if share > 0.99 else 0)} of the {family['objects']:,} objects "
                f"in that family that appear in an encounter are named {html.escape(family['name'])}"
            )
        caption += "."
    return {
        "lat_edges": lat_edges.tolist(),
        "alt_edges": alt_edges_np.tolist(),
        "counts": grid.tolist(),
        "caption": caption,
    }


def longitude_shares(frame: pd.DataFrame, window: dict | None) -> dict | None:
    """Share of encounters per longitude sector, over the ground and inertially."""
    if "lon_deg" not in frame.columns:
        return None
    edges = np.arange(-180, 180 + SECTOR_DEG, SECTOR_DEG)
    n = len(frame)
    sectors = len(edges) - 1
    ground = np.histogram(frame["lon_deg"].to_numpy(), bins=edges)[0] / n * 100.0
    inertial = np.histogram(frame["ra_deg"].to_numpy(), bins=edges)[0] / n * 100.0
    even = 100.0 / sectors
    g_lo, g_hi, i_lo, i_hi = ground.min(), ground.max(), inertial.min(), inertial.max()

    # Patterns are put in words only when the sectors hold enough encounters to show one.
    enough = n >= MIN_PER_BIN * sectors
    ground_even = enough and g_hi / max(g_lo, 1e-9) < 1.15
    inertial_uneven = enough and i_hi / max(i_lo, 1e-9) > 1.5
    caption = (
        f"Over the ground, each {SECTOR_DEG}° sector of longitude holds between {g_lo:.2f}% and "
        f"{g_hi:.2f}% of encounters (an even spread is {even:.2f}%)"
    )
    caption += ": no part of the ground is favoured." if ground_even else "."
    turns = window["hours"] / SIDEREAL_DAY_HOURS if window else 0.0
    if ground_even and turns >= 1.0:
        during = ("during the window" if window["from_summary"]
                  else "between the first and the last encounter")
        caption += (
            f" A likely cause: Earth turns {turns:.1f} times under the orbits {during}, "
            "which carries them over every longitude."
        )
    caption += (
        f" In the inertial frame the same sectors hold between {i_lo:.2f}% and {i_hi:.2f}%"
    )
    caption += (
        ": the encounters do favour some directions in space, as the dashed line in this "
        "chart and the globe's inertial view both show."
        if inertial_uneven else "."
    )
    if not enough:
        caption += (
            f" With {count(n, 'encounter')}, fewer than {MIN_PER_BIN} per sector on average, "
            "the differences between sectors are not read as a pattern."
        )
    return {
        "edges": edges.tolist(),
        "ground": np.round(ground, 3).tolist(),
        "inertial": np.round(inertial, 3).tolist(),
        # Hover text comes from the unrounded shares, formatted as the caption's are, so a label
        # is never rounded twice and always agrees with the caption.
        "ground_text": [f"{v:.2f}" for v in ground],
        "inertial_text": [f"{v:.2f}" for v in inertial],
        "even": round(even, 3),
        "caption": caption,
    }


# --------------------------------------------------------------------------- #
# Page data
# --------------------------------------------------------------------------- #
def points_payload(shown: pd.DataFrame) -> dict:
    """Compact per-point columns for the globe and its hover labels.

    A missing value in an optional column becomes ``null``; the page prints a
    dash for it and leaves the point out of a colouring it has no value for.
    """
    def rounded(column: str, digits: int):
        if column not in shown.columns:
            return None
        values = np.round(pd.to_numeric(shown[column], errors="coerce").to_numpy("float64"), digits)
        gaps = np.isnan(values)
        if gaps.all():
            return None
        if gaps.any():
            return [None if gap else value for value, gap in zip(values.tolist(), gaps.tolist())]
        return values.tolist()

    def coded(column_1: str, column_2: str, missing: str, lower: bool = False):
        both = pd.concat([shown[column_1], shown[column_2]])
        both = both.where(both.notna(), missing).astype(str)
        if lower:
            both = both.str.lower()
        codes, labels = pd.factorize(both, sort=True)
        return list(labels), codes[:len(shown)].tolist(), codes[len(shown):].tolist()

    def ids(column: str):
        values = pd.to_numeric(shown[column], errors="coerce")
        return [None if pd.isna(v) else int(v) for v in values.tolist()]

    out = {
        "x": rounded("x_km", 1), "y": rounded("y_km", 1), "z": rounded("z_km", 1),
        "xe": rounded("xe_km", 1), "ye": rounded("ye_km", 1),
        "lat": rounded("lat_deg", 2), "lon": rounded("lon_deg", 2),
        "miss": rounded("miss_distance_km", 6),
        "speed": rounded("relative_speed_km_s", 3),
        "alt": rounded("altitude_km", 1),
        "t": None if "unix_s" not in shown.columns
        else np.round(shown["unix_s"].to_numpy()).astype("int64").tolist(),
        "ss": None if "both_starlink" not in shown.columns
        else shown["both_starlink"].astype(int).tolist(),
        "names": None, "n1": None, "n2": None, "id1": None, "id2": None,
        "types": None, "t1": None, "t2": None,
    }
    if {"name_1", "name_2"} <= set(shown.columns):
        out["names"], out["n1"], out["n2"] = coded("name_1", "name_2", "unnamed object")
    if {"norad_1", "norad_2"} <= set(shown.columns):
        out["id1"], out["id2"] = ids("norad_1"), ids("norad_2")
    if {"type_1", "type_2"} <= set(shown.columns):
        out["types"], out["t1"], out["t2"] = coded("type_1", "type_2", "type not given", lower=True)
    return out


def color_modes(shown: pd.DataFrame) -> dict:
    """Colour-scale limits for each quantity the points can be coloured by."""
    modes: dict[str, dict] = {}
    miss_max = float(shown["miss_distance_km"].max())
    modes["miss_distance_km"] = {
        "key": "miss", "label": "Miss distance", "unit": "km",
        "min": 0.0,
        "max": 1.0 if miss_max <= 1.0 else math.ceil(miss_max * 2 - 1e-9) / 2,
        "data_min": float(shown["miss_distance_km"].min()), "data_max": miss_max,
        "missing": 0,
    }
    for column, key, label, unit in (
        ("relative_speed_km_s", "speed", "Relative speed", "km/s"),
        ("altitude_km", "alt", "Altitude", "km"),
    ):
        if column not in shown.columns or shown[column].isna().all():
            continue
        values = shown[column].to_numpy("float64")
        lo, hi = np.nanpercentile(values, [1, 99])
        if hi <= lo:
            lo, hi = float(np.nanmin(values)), float(np.nanmax(values)) + 1e-9
        have = int((~np.isnan(values)).sum())
        modes[column] = {
            # Number of values when they are all the same (the page then names the value
            # instead of a percentile range), else 0.
            "flat": have if float(np.nanmax(values)) == float(np.nanmin(values)) else 0,
            "key": key, "label": label, "unit": unit,
            "min": float(lo), "max": float(hi),
            "data_min": float(np.nanmin(values)), "data_max": float(np.nanmax(values)),
            "missing": int(np.isnan(values).sum()),
        }
    return modes


def header_stats(
    frame: pd.DataFrame, shown: pd.DataFrame, summary: dict | None,
) -> tuple[list[dict], str, dict | None]:
    """The key numbers in the header, the sentence under the title, and the time window.

    The window is the screening window when a run summary describes this file.
    Without one, all the CSV can tell is the span between its first and last
    time of closest approach, and the header says that instead.
    """
    total, n_shown = len(frame), len(shown)
    miss = frame["miss_distance_km"]
    threshold = summary.get("threshold_km") if summary else None

    tiles = [{
        "label": "Encounters found", "value": f"{total:,}",
        "sub": (f"two objects within {threshold:g} km" if threshold
                else f"miss distance up to {miss.max():.2f} km"),
    }]
    if n_shown < total:
        tiles.append({
            "label": "Plotted on the globe", "value": f"{n_shown:,}",
            "sub": f"the closest {pct(n_shown, total)}, all under "
                   f"{ceil_to(float(shown['miss_distance_km'].max()), 3):.3f} km",
        })
    else:
        tiles.append({
            "label": "Plotted on the globe", "value": f"{n_shown:,}",
            "sub": "all of them" if total > 1 else "the only one",
        })

    closest = frame.loc[miss.idxmin()]
    pair = "smallest miss distance in the file"
    if {"name_1", "name_2"} <= set(frame.columns) and pd.notna(closest["name_1"]) \
            and pd.notna(closest["name_2"]):
        pair = f"{closest['name_1']} × {closest['name_2']}"
    tiles.append({"label": "Closest approach", "value": f"{miss.min():.3f} km", "sub": pair})

    if {"norad_1", "norad_2"} <= set(frame.columns):
        involved = pd.unique(pd.concat([frame["norad_1"], frame["norad_2"]]).dropna()).size
        screened = summary.get("objects") if summary else None
        tiles.append({
            "label": "Objects involved", "value": f"{involved:,}",
            "sub": f"of {screened:,} screened" if screened else "in at least one encounter",
        })

    window = None
    if summary and summary.get("window_hours") and summary.get("window_start"):
        window = {"hours": float(summary["window_hours"]), "from_summary": True}
        tiles.append({
            "label": "Forecast window", "value": f"{summary['window_hours']:g} h",
            "sub": f"from {summary['window_start']:%Y-%m-%d %H:%M} UTC",
        })
    elif "unix_s" in frame.columns:
        first = datetime.fromtimestamp(float(frame["unix_s"].min()), tz=timezone.utc)
        last = datetime.fromtimestamp(float(frame["unix_s"].max()), tz=timezone.utc)
        hours = (last - first).total_seconds() / 3600.0
        if hours * 60 >= 1:
            window = {"hours": hours, "from_summary": False}
            tiles.append({
                "label": "Encounter times span", "value": span_text(hours),
                "sub": f"first to last closest approach, from {first:%Y-%m-%d %H:%M} UTC",
            })

    what = "Each point is one predicted close approach between two catalogued objects, drawn where it happens. "
    if n_shown < total:
        what += f"The globe shows the closest {n_shown:,}; the charts count all {total:,}."
    elif total > 1:
        what += f"The globe and the charts show all {total:,}."
    else:
        what += "The file holds one encounter; the globe and the charts show it."
    return tiles, what, window


def closest_table(shown: pd.DataFrame) -> list[int]:
    """Positions (in plotting order) of the closest encounters, closest first."""
    order = np.argsort(shown["miss_distance_km"].to_numpy(), kind="stable")
    return order[:CLOSEST_LISTED].tolist()


def build_payload(
    frame: pd.DataFrame, shown: pd.DataFrame, color_by: str, source: Path,
    summary: dict | None, inclinations: pd.Series | None, notes: list[str] | None = None,
) -> dict:
    total = len(frame)
    tiles, what, window = header_stats(frame, shown, summary)
    families = orbit_families(frame, inclinations)
    altitude = altitude_profile(frame)
    modes = color_modes(shown)
    if color_by not in modes:
        raise SystemExit(
            f"--color-by {color_by} needs a column this alert file does not have. "
            f"Available: {', '.join(modes)}."
        )

    land = {"rings": None, "mask": None, "step": LAND_GRID_DEG}
    if "lon_deg" in frame.columns and LAND_FILE.exists():
        rings = decode_land(LAND_FILE)
        mask = land_mask(rings, LAND_GRID_DEG)
        land["rings"] = [[c for point in ring for c in point] for ring in rings]
        land["mask"] = ["".join("1" if cell else "0" for cell in row) for row in mask]

    radius = np.sqrt((shown[["x_km", "y_km", "z_km"]] ** 2).sum(axis=1))
    return {
        "earth_radius_km": EARTH_RADIUS_KM,
        "extent_km": float(max(radius.max(), EARTH_RADIUS_KM) * 1.02),
        "shell_km": float(np.percentile(radius, 99)),
        "total": total,
        "shown": len(shown),
        "source_file": source.name,
        "run_id": summary["run_id"] if summary else None,
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "tiles": tiles,
        "what": what,
        "color_by": color_by,
        "modes": modes,
        "has_ground": "lon_deg" in frame.columns,
        "has_pairs": "both_starlink" in frame.columns,
        "pair_counts": None if "both_starlink" not in shown.columns else {
            "starlink": int(shown["both_starlink"].sum()),
            "other": int((~shown["both_starlink"]).sum()),
        },
        "turns": None if not window else round(window["hours"] / SIDEREAL_DAY_HOURS, 1),
        "turns_during": None if not window else (
            "during the window" if window["from_summary"]
            else "between the first and the last encounter"),
        "notes": notes or [],
        "points": points_payload(shown),
        "closest": closest_table(shown),
        "land": land,
        "families": families,
        "latitude": latitude_profile(frame, families, inclinations),
        "altitude": altitude,
        "grid": lat_alt_grid(frame, altitude["edges"], families, inclinations),
        "longitude": longitude_shares(frame, window),
        "lat_band_deg": LAT_BAND_DEG,
        "shell_width_km": SHELL_KM,
        "sector_deg": SECTOR_DEG,
    }


# --------------------------------------------------------------------------- #
# Page
# --------------------------------------------------------------------------- #
PAGE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Orbital Sentinel · Encounter map</title>
<style>
  :root {
    --bg: #04060b; --panel: rgba(10,16,28,.86); --panel-solid: #0a101c;
    --line: rgba(120,160,210,.16); --line-strong: rgba(120,160,210,.32);
    --text: #dbe6f5; --muted: #8295b0; --faint: #5a6c86; --accent: #5cc8ff;
    --s1: #338ced; --s2: #e76624; --s3: #00a888; --s4: #d28e05;
    --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: var(--bg); color: var(--text); }
  body { font: 13px/1.45 var(--sans); min-height: 100vh; display: flex; flex-direction: column;
    padding: 12px; gap: 12px; }
  b { font-weight: 650; }
  .card { background: var(--panel-solid); border: 1px solid var(--line); border-radius: 10px; }
  .lbl { font: 600 10.5px var(--sans); color: var(--muted); text-transform: uppercase; letter-spacing: .08em; }
  .mono { font-family: var(--mono); }

  header { display: flex; gap: 22px; align-items: stretch; padding: 12px 16px; flex-wrap: wrap; }
  #title { flex: 1 1 340px; min-width: 280px; display: flex; flex-direction: column; justify-content: center; }
  #title h1 { margin: 2px 0 4px; font-size: 21px; font-weight: 650; letter-spacing: .01em; }
  #title p { margin: 0; color: var(--muted); max-width: 640px; }
  #title .src { margin-top: 5px; font-size: 11.5px; color: var(--muted); }
  #tiles { display: flex; gap: 0; flex: 0 1 auto; flex-wrap: wrap; align-items: stretch; align-self: center; }
  /* Tiles start at the top, so their labels and values share a line whatever the sub-text's length. */
  .tile { padding: 4px 16px; border-left: 1px solid var(--line); min-width: 120px; max-width: 190px;
    display: flex; flex-direction: column; justify-content: flex-start; }
  .tile b { display: block; font: 600 20px/1.25 var(--mono); color: var(--text); white-space: nowrap; }
  .tile small { display: block; color: var(--muted); font-size: 11.5px; line-height: 1.3; }

  #main { flex: 0 0 auto; display: grid; grid-template-columns: minmax(0, 1fr) 330px 330px; gap: 12px;
    height: 640px; }
  #globeCard { position: relative; overflow: hidden; min-height: 0; display: flex; flex-direction: column;
    background: radial-gradient(ellipse at 50% 55%, #0a1220 0%, #060a13 55%, #04060b 100%); }
  #controls { display: flex; flex-wrap: wrap; gap: 8px 18px; padding: 10px 14px 0; align-items: center; z-index: 3; }
  .ctl { display: flex; align-items: center; gap: 8px; }
  .seg { display: inline-flex; border: 1px solid var(--line-strong); border-radius: 7px; overflow: hidden; }
  .seg button { background: none; border: 0; border-left: 1px solid var(--line); color: var(--muted);
    font: 12px var(--sans); padding: 5px 10px; cursor: pointer; white-space: nowrap; }
  .seg button:first-child { border-left: 0; }
  .seg button:hover { color: var(--text); }
  .seg button[aria-pressed="true"] { background: rgba(92,200,255,.14); color: var(--text);
    box-shadow: inset 0 -2px 0 var(--accent); }
  .seg button:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
  #globeWrap { position: relative; flex: 1 1 auto; min-height: 0; }
  #globe { position: absolute; inset: 0; }
  #globeNote { display: grid; grid-template-columns: minmax(0, var(--n1, 1fr)) minmax(0, var(--n2, 1fr)) minmax(0, var(--n3, 1fr)); gap: 4px 20px;
    padding: 8px 14px 10px; border-top: 1px solid var(--line); font-size: 11.5px; line-height: 1.4;
    color: var(--muted); background: rgba(6,10,19,.6); }
  #globeNote b { color: var(--text); }
  .swatch { display: inline-block; width: 26px; height: 8px; border-radius: 4px; margin-right: 6px; vertical-align: 0; }
  .ring { display: inline-block; width: 11px; height: 11px; border-radius: 50%; border: 2px solid #fff; margin-right: 5px; vertical-align: -2px; }
  #hint { margin-left: auto; font-size: 11.5px; color: var(--muted); white-space: nowrap; }
  .nb { white-space: nowrap; }
  #loading { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    color: var(--muted); z-index: 2; pointer-events: none; }

  .chart { padding: 11px 12px 12px; display: flex; flex-direction: column; min-height: 0; min-width: 0; }
  .chart h2 { margin: 0; }
  .chart .sub { color: var(--muted); font-size: 11.5px; margin-top: 3px; line-height: 1.5; }
  .chart .plot { flex: 1 1 auto; min-height: 150px; margin-top: 4px; }
  .chart .cap { font-size: 12.5px; color: #c3d0e2; margin: 6px 0 0; }
  .chart .cap b { color: var(--text); }
  .key { white-space: nowrap; }
  .key i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 4px; vertical-align: -1px; }
  .key i.ln { height: 0; width: 16px; border-top: 2px solid; border-radius: 0; vertical-align: 3px; }
  .key i.dash { border-top-style: dashed; }
  .key i.dots { border-top-style: dotted; }

  #more { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr) minmax(0, 1.05fr); gap: 12px; }
  #more.two { grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); }
  #more .chart .plot { min-height: 270px; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 12px; }
  th { color: var(--muted); font: 600 10px var(--sans); text-transform: uppercase; letter-spacing: .05em;
    text-align: left; padding: 3px 6px 5px; border-bottom: 1px solid var(--line-strong); }
  td { padding: 4px 6px; border-bottom: 1px solid var(--line); vertical-align: top; }
  td.num, th.num { text-align: right; font-family: var(--mono); white-space: nowrap; }
  td.t { font-family: var(--mono); color: var(--muted); white-space: nowrap; }
  td .meta { font: 11px var(--mono); color: var(--muted); }
  tbody tr { cursor: default; }
  tbody tr:hover { background: rgba(92,200,255,.07); }
  footer { color: var(--muted); font-size: 11.5px; display: flex; gap: 6px 22px; flex-wrap: wrap; padding: 0 4px 4px; }
  footer span b { color: var(--text); font-weight: 600; }
  footer .note { color: #ffd84d; }

  @media (min-width: 1500px) { #main { grid-template-columns: minmax(0, 1fr) 350px 350px; } }
  @media (max-width: 1340px) {
    #hint { display: none; }
    #controls { gap: 8px 14px; }
    .seg button { padding: 5px 8px; }
    #globeNote { gap: 4px 16px; }
  }
  @media (max-width: 1180px) {
    #main { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); height: auto !important; }
    #globeCard { grid-column: 1 / -1; height: 640px; }
    #globeNote { grid-template-columns: minmax(0, 1fr); }
    #main .chart .plot { height: 420px; flex: 0 0 auto; }
    #more { grid-template-columns: minmax(0, 1fr); }
  }
  @media (max-width: 700px) {
    #main { grid-template-columns: minmax(0, 1fr); }
    .tile { border-left: 0; padding-left: 0; }
  }
</style>
</head>
<body>
<header class="card">
  <div id="title">
    <div class="lbl">Orbital Sentinel · encounter map</div>
    <h1>Where close approaches happen</h1>
    <p id="what"></p>
    <div class="src" id="src">__SOURCE__</div>
  </div>
  <div id="tiles"></div>
</header>

<section id="main">
  <div class="card" id="globeCard">
    <div id="controls"></div>
    <div id="globeWrap">
      <div id="globe"></div>
      <div id="loading">Drawing the globe…</div>
    </div>
    <div id="globeNote"></div>
  </div>
  <div class="card chart" id="latCard">
    <h2 class="lbl">Encounters by latitude</h2>
    <div class="sub" id="latSub"></div>
    <div class="plot" id="latPlot"></div>
    <p class="cap" id="latCap"></p>
  </div>
  <div class="card chart" id="altCard">
    <h2 class="lbl">Encounters by altitude</h2>
    <div class="sub" id="altSub"></div>
    <div class="plot" id="altPlot"></div>
    <p class="cap" id="altCap"></p>
  </div>
</section>

<section id="more">
  <div class="card chart" id="gridCard">
    <h2 class="lbl">Latitude against altitude</h2>
    <div class="sub" id="gridSub"></div>
    <div class="plot" id="gridPlot"></div>
    <p class="cap" id="gridCap"></p>
  </div>
  <div class="card chart" id="lonCard">
    <h2 class="lbl">Encounters by longitude, in both frames</h2>
    <div class="sub" id="lonSub"></div>
    <div class="plot" id="lonPlot"></div>
    <p class="cap" id="lonCap"></p>
  </div>
  <div class="card chart" id="listCard">
    <h2 class="lbl" id="listTitle"></h2>
    <div class="sub" id="listSub"></div>
    <table><thead id="listHead"></thead><tbody id="listBody"></tbody></table>
  </div>
</section>

<footer id="foot"><span><b>__SOURCE__</b></span></footer>

__PLOTLY__
<script>
(function () {
  "use strict";
  const D = __DATA__;
  const C = { bg: "#04060b", panel: "#0a101c", line: "rgba(120,160,210,.16)", lineStrong: "rgba(120,160,210,.32)",
    text: "#dbe6f5", muted: "#8295b0", faint: "#5a6c86", accent: "#5cc8ff",
    s1: "#338ced", s2: "#e76624", s3: "#00a888", s4: "#d28e05" };
  const SANS = '-apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif';
  const MONO = 'ui-monospace, "SF Mono", Menlo, Consolas, monospace';
  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const num = (v, d = 0) => Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
  const one = (n, single, many) => (n === 1 ? single : many);
  const ALL = D.total === 1 ? "The one encounter" : `All ${num(D.total)} encounters`;
  const rad = Math.PI / 180;
  const R = D.earth_radius_km;
  const P = D.points, N = P.x.length;

  // ---------------------------------------------------------------- header
  $("what").textContent = D.what;
  $("tiles").innerHTML = D.tiles.map((t) =>
    `<div class="tile"><span class="lbl">${esc(t.label)}</span><b>${esc(t.value)}</b><small>${t.sub.indexOf(" × ") < 0 ? esc(t.sub) : esc(t.sub).split(" × ").map((p) => `<span class="nb">${p}</span>`).join(" × ")}</small></div>`).join("");
  // The source line is static text in the page; the rest of the footer is added after it.
  $("foot").insertAdjacentHTML("beforeend",
    `<span>Input: ${esc(D.source_file)}${D.run_id ? ` · run ${esc(D.run_id)}` : ""}</span>` +
    D.notes.map((n) => `<span class="note">Note: ${esc(n)}</span>`).join("") +
    `<span>Positions: SGP4 on public element sets, at the time of closest approach. Latitude is geocentric.</span>` +
    (D.has_ground ? `<span>Ground frame: the engine's TEME position turned about the pole by Greenwich mean sidereal time at each encounter's own time.</span>` : "") +
    `<span>Page built ${esc(D.generated_utc)}</span>`);

  // The globe row fills what is left of the first screen under the header.
  function fit() {
    const head = document.querySelector("header").getBoundingClientRect().height;
    $("main").style.height = Math.max(500, window.innerHeight - head - 36) + "px";
  }
  fit();
  window.addEventListener("resize", fit);

  // ---------------------------------------------------------------- state
  const modeKeys = Object.keys(D.modes);
  const state = { frame: D.has_ground ? "ground" : "inertial", color: D.color_by, pairs: "all" };

  function utc(t) { return new Date(t * 1000).toISOString().slice(0, 19).replace("T", " ") + " UTC"; }
  function latText(v) { return `${Math.abs(v).toFixed(1)}° ${v >= 0 ? "N" : "S"}`; }
  function lonText(v) { return `${Math.abs(v).toFixed(1)}° ${v >= 0 ? "E" : "W"}`; }
  function objLine(nameIdx, idArr, typeIdx, i) {
    const name = P.names ? esc(P.names[nameIdx[i]]) : "object";
    const bits = [];
    if (idArr && idArr[i] != null) bits.push("NORAD " + idArr[i]);
    if (P.types) bits.push(P.types[typeIdx[i]]);
    return `<b>${name}</b>` + (bits.length ? `  <span style="color:${C.muted}">${bits.join(" · ")}</span>` : "");
  }
  function hover(i) {
    const rows = [];
    rows.push(P.names || P.id1 ? objLine(P.n1, P.id1, P.t1, i) : "<b>Encounter</b>");
    if (P.names || P.id2) rows.push(objLine(P.n2, P.id2, P.t2, i));
    rows.push(`Miss distance  <b>${P.miss[i].toFixed(3)} km</b>`);
    if (P.speed) rows.push(`Relative speed  <b>${P.speed[i] == null ? "—" : P.speed[i].toFixed(2) + " km/s"}</b>`);
    rows.push(`Altitude  <b>${P.alt[i] == null ? "—" : num(P.alt[i]) + " km"}</b>`);
    if (P.t) rows.push(`Closest approach  <b>${utc(P.t[i])}</b>`);
    rows.push(P.lon ? `Over  <b>${latText(P.lat[i])}, ${lonText(P.lon[i])}</b>` : `Latitude  <b>${latText(P.lat[i])}</b>`);
    return rows.join("<br>");
  }
  const TEXT = new Array(N);
  for (let i = 0; i < N; i++) TEXT[i] = hover(i);

  // ---------------------------------------------------------------- Earth
  // Sphere vertices on a 1-degree grid; land shading from the rasterised outlines.
  const earth = (function () {
    const step = D.land.step, nlat = Math.round(180 / step), nlon = Math.round(360 / step);
    const cell = (r, c) => (D.land.mask ? (D.land.mask[Math.min(Math.max(r, 0), nlat - 1)].charCodeAt(((c % nlon) + nlon) % nlon) === 49 ? 1 : 0) : 0);
    const x = [], y = [], z = [], land = [], plain = [];
    for (let i = 0; i <= nlat; i++) {
      const lat = (-90 + i * step) * rad, rx = [], ry = [], rz = [], rl = [], rp = [];
      for (let j = 0; j <= nlon; j++) {
        const lon = (-180 + j * step) * rad;
        rx.push(R * Math.cos(lat) * Math.cos(lon)); ry.push(R * Math.cos(lat) * Math.sin(lon)); rz.push(R * Math.sin(lat));
        rl.push((cell(i - 1, j - 1) + cell(i - 1, j) + cell(i, j - 1) + cell(i, j)) / 4);
        rp.push(0);
      }
      x.push(rx); y.push(ry); z.push(rz); land.push(rl); plain.push(rp);
    }
    return { x, y, z, land, plain };
  })();

  function graticule() {
    const x = [], y = [], z = [], r = R * 1.002;
    for (let lon = -180; lon < 180; lon += 30) {
      for (let lat = -90; lat <= 90; lat += 3) { x.push(r * Math.cos(lat * rad) * Math.cos(lon * rad)); y.push(r * Math.cos(lat * rad) * Math.sin(lon * rad)); z.push(r * Math.sin(lat * rad)); }
      x.push(null); y.push(null); z.push(null);
    }
    for (let lat = -60; lat <= 60; lat += 30) {
      for (let lon = -180; lon <= 180; lon += 3) { x.push(r * Math.cos(lat * rad) * Math.cos(lon * rad)); y.push(r * Math.cos(lat * rad) * Math.sin(lon * rad)); z.push(r * Math.sin(lat * rad)); }
      x.push(null); y.push(null); z.push(null);
    }
    return { type: "scatter3d", mode: "lines", x, y, z, hoverinfo: "skip", showlegend: false,
      line: { color: "rgba(120,160,210,0.22)", width: 1 } };
  }
  function coast() {
    const x = [], y = [], z = [], r = R * 1.003;
    for (const ring of D.land.rings) {
      for (let k = 0; k < ring.length; k += 2) {
        const lon = ring[k] * rad, lat = ring[k + 1] * rad;
        x.push(r * Math.cos(lat) * Math.cos(lon)); y.push(r * Math.cos(lat) * Math.sin(lon)); z.push(r * Math.sin(lat));
      }
      x.push(null); y.push(null); z.push(null);
    }
    return { type: "scatter3d", mode: "lines", x, y, z, hoverinfo: "skip", showlegend: false,
      line: { color: "rgba(150,190,235,0.75)", width: 1.5 } };
  }
  const GRAT = graticule(), COAST = D.land.rings ? coast() : null;
  const NEAR_KM = 0.25;   // encounters closer than this are drawn larger
  // Miss-distance classes: upper bound (km), size factor, opacity.
  const TIERS = [[NEAR_KM, 1.75, 0.95], [1, 1, 0.92], [2.5, 0.8, 0.7], [Infinity, 0.6, 0.45]];

  // ---------------------------------------------------------------- colour
  // Miss distance follows the console's classes: under 1 km red (lighter = closer),
  // 1 to 2.5 km orange, 2.5 km and over yellow.
  function missScale(max) {
    const stops = [[0, "#ffffff"], [0.15, "#ffd9d0"], [0.4, "#ff8a80"], [0.7, "#ff4d4f"], [1, "#a8303a"]];
    if (max > 1) stops.push([1, "#ff9f40"], [Math.min(2.5, max), "#ff9f40"]);
    if (max > 2.5) stops.push([2.5, "#ffd84d"], [max, "#ffd84d"]);
    return stops.map(([v, c]) => [Math.min(v / max, 1), c]);
  }
  // The light end of Viridis, as before but from 60% up: its blue and teal part cannot be told
  // from the blue of the globe, and most points sit at the low end of the altitude scale.
  const SEQ = [[0, "#22a884"], [0.25, "#44bf70"], [0.5, "#7ad151"], [0.75, "#bddf26"], [1, "#fde725"]];
  function colorAxis() {
    const m = D.modes[state.color];
    const axis = {
      cmin: m.min, cmax: m.max, colorscale: m.key === "miss" ? missScale(m.max) : SEQ,
      colorbar: { title: { text: `${m.label} (${m.unit})`, side: "right", font: { color: C.text, size: 12.5, family: SANS } },
        thickness: 12, len: 0.6, x: 0.985, xanchor: "right", y: 0.5, outlinewidth: 0,
        // A backing in the card's colour at this spot, so that points do not show through the bar and
        // its title when the reader zooms in. Just short of opaque: a fully opaque one makes Chrome
        // draw the control labels above the globe with a different text smoothing.
        bgcolor: "rgba(6,9,17,.97)",
        tickfont: { color: C.text, size: 11.5, family: MONO }, ticks: "outside", ticklen: 4, tickcolor: C.lineStrong },
    };
    if (m.key === "miss" && m.max <= 1) axis.colorbar.dtick = 0.25;
    if (m.key === "alt") axis.colorbar.tickformat = ",d";
    return axis;
  }
  function colorNote(plotted) {
    const m = D.modes[state.color];
    if (m.key === "miss") {
      let s = "<b>Colour</b>: miss distance. Red is under 1 km; the closer, the lighter, down to white";
      if (m.max > 1) s += "; 1–2.5 km is orange";
      if (m.max > 2.5) s += "; 2.5 km and over is yellow";
      return s + ".";
    }
    const d = m.key === "speed" ? 1 : 0, what = m.label.toLowerCase();
    if (m.flat) return `<b>Colour</b>: ${what} at closest approach. ${m.flat === 1 ? "The one value is" : "Every value is"} ${num(m.data_min, d)} ${m.unit}, so there is one colour.`;
    // The limits are set once at build time, over every plotted encounter that has a value,
    // and stay the same whichever pairs are shown, so a colour means the same in each view.
    const basis = (D.shown < D.total ? `the closest ${num(D.shown)} encounters` : `all ${num(D.total)} encounters`) +
      (m.missing ? ` that have a value (${num(D.shown - m.missing)})` : "");
    let s = `<b>Colour</b>: ${what} at closest approach. The scale runs from the 1st to the 99th percentile of ${basis} ` +
      `(${num(m.min, d)}–${num(m.max, d)} ${m.unit})`;
    if (state.pairs === "all" || !plotted || !plotted.length) return s + "; values beyond it take the end colour.";
    let lo = Infinity, hi = -Infinity;
    plotted.forEach((i) => { const v = P[m.key][i]; if (v < lo) lo = v; if (v > hi) hi = v; });
    return s + `, whichever pairs are shown; values beyond it take the end colour. The ${num(plotted.length)} plotted here ` +
      (lo === hi ? `are all at ${num(lo, d)} ${m.unit}.` : `span ${num(lo, d)}–${num(hi, d)} ${m.unit}.`);
  }

  // ---------------------------------------------------------------- globe
  // Start above 22° N, 12° E with the busiest shell filling the card, whatever the card's shape.
  function startCamera() {
    const box = $("globe").getBoundingClientRect(), wide = box.width / Math.max(box.height, 1);
    const dist = 1.4 * Math.max(1, 1.25 / wide) * D.shell_km / D.extent_km, la = 22 * rad, lo = 12 * rad;
    return { eye: { x: dist * Math.cos(la) * Math.cos(lo), y: dist * Math.cos(la) * Math.sin(lo), z: dist * Math.sin(la) },
      up: { x: 0, y: 0, z: 1 }, center: { x: 0, y: 0, z: 0 } };
  }
  // Until the reader turns or zooms the globe, it is fitted again whenever its card changes shape.
  let turned = false, refitting = false;
  function refit() {
    if (turned || !$("globe").data) return;
    refitting = true;
    Plotly.relayout("globe", { "scene.camera": startCamera() }).then(() => { refitting = false; }, () => { refitting = false; });
  }

  // The camera for a redraw: the reader's own view once they have turned or zoomed the globe.
  function viewCamera() {
    const g = $("globe");
    if (turned) {
      try { return g._fullLayout.scene._scene.getCamera(); } catch (e) { /* fall through */ }
      if (g.layout && g.layout.scene && g.layout.scene.camera) return g.layout.scene.camera;
    }
    return startCamera();
  }

  function render() {
    const ground = state.frame === "ground";
    const X = ground ? P.xe : P.x, Y = ground ? P.ye : P.y, key = D.modes[state.color].key;
    // A point is drawn when it is in the chosen group and has a value for the chosen colouring.
    const inGroup = (i) => state.pairs === "all" || (state.pairs === "starlink") === (P.ss[i] === 1);
    const idx = [];
    let noValue = 0;
    for (let i = 0; i < N; i++) if (inGroup(i)) { if (P[key][i] == null) noValue++; else idx.push(i); }
    const ringIdx = D.closest.filter((i) => inGroup(i) && P[key][i] != null);
    const pickR = (a) => ringIdx.map((i) => a[i]);

    const traces = [
      { type: "surface", x: earth.x, y: earth.y, z: earth.z, surfacecolor: ground ? earth.land : earth.plain,
        cmin: 0, cmax: 1, colorscale: [[0, "#0b1a30"], [1, "#1f3f63"]], showscale: false, hoverinfo: "skip",
        lighting: { ambient: 0.82, diffuse: 0.45, specular: 0.04, roughness: 1, fresnel: 0.05 },
        lightposition: { x: 20000, y: -6000, z: 12000 }, contours: { x: { highlight: false }, y: { highlight: false }, z: { highlight: false } } },
      GRAT,
    ];
    if (ground && COAST) traces.push(COAST);
    const small = N > 40000 ? 1.6 : N > 5000 ? 2.3 : 3.4;
    const cloud = (sel, size, opacity) => ({ type: "scatter3d", mode: "markers", x: sel.map((i) => X[i]), y: sel.map((i) => Y[i]), z: sel.map((i) => P.z[i]),
      text: sel.map((i) => TEXT[i]), hovertemplate: "%{text}<extra></extra>", showlegend: false,
      marker: { size, color: sel.map((i) => P[key][i]), coloraxis: "coloraxis", opacity, line: { width: 0 } } });
    const first = !$("globe").data;
    // Farthest class first, so closer encounters are drawn larger and more solid.
    for (let k = TIERS.length - 1; k >= 0; k--) {
      const lo = k ? TIERS[k - 1][0] : -Infinity, hi = TIERS[k][0];
      const sel = idx.filter((i) => P.miss[i] >= lo && P.miss[i] < hi);
      if (sel.length) traces.push(cloud(sel, small * TIERS[k][1], TIERS[k][2]));
    }
    traces.push({ type: "scatter3d", mode: "markers", x: pickR(X), y: pickR(Y), z: pickR(P.z), text: pickR(TEXT),
      hovertemplate: "%{text}<extra></extra>", showlegend: false,
      marker: { size: 9, symbol: "circle-open", color: "#ffffff", line: { width: 2, color: "#ffffff" } } });

    const M = D.extent_km, hidden = { visible: false, showspikes: false, range: [-M, M] };
    const layout = {
      paper_bgcolor: "rgba(0,0,0,0)", margin: { l: 0, r: 0, t: 0, b: 0 }, showlegend: false, uirevision: "keep",
      font: { family: SANS, color: C.text },
      scene: { bgcolor: "rgba(0,0,0,0)", aspectmode: "cube", xaxis: hidden, yaxis: hidden, zaxis: hidden,
        dragmode: "turntable", domain: { x: [0, 1], y: [0, 1] },
        camera: viewCamera() },
      coloraxis: colorAxis(),
      hoverlabel: { bgcolor: "#0a101c", bordercolor: "rgba(120,160,210,.55)", align: "left",
        font: { family: SANS, size: 12.5, color: C.text } },
    };
    const config = { displaylogo: false, scrollZoom: true, responsive: true,
      modeBarButtonsToRemove: ["tableRotation", "resetCameraLastSave3d", "hoverClosest3d"],
      toImageButtonOptions: { filename: "encounter-map", scale: 2 } };
    Plotly.react("globe", traces, layout, config).then(() => {
      $("loading").style.display = "none";
      if (first) $("globe").on("plotly_relayout", (e) => {
        // Any camera change that did not come from refit() is the reader turning or zooming the globe.
        if (!refitting && e && Object.keys(e).some((k) => k.indexOf("scene.camera") === 0)) turned = true;
      });
    });

    const shownHere = idx.length;
    const frameNote = ground
      ? "<b>Frame</b>: over the ground. Each point is above the place on Earth it passed over at its time of closest approach."
      : `<b>Frame</b>: inertial (TEME), the frame the engine computes in. Earth turns under these positions${D.turns >= 0.1 ? `, ${D.turns.toFixed(1)} times ${D.turns_during}` : ""}, so no coastlines are drawn.`;
    const scale = D.modes[state.color].key === "miss" ? missScale(D.modes[state.color].max) : SEQ;
    const swatch = `<span class="swatch" style="background:linear-gradient(90deg,${scale.map(([v, c]) => `${c} ${(100 * v).toFixed(0)}%`).join(",")})"></span>`;
    const outOf = state.pairs === "all"
      ? (D.shown < D.total ? `, the closest of ${num(D.total)}` : "")
      : (D.shown < D.total ? `, out of the closest ${num(D.shown)} of ${num(D.total)}` : ` of ${num(D.total)}`);
    const nearHere = idx.filter((i) => P.miss[i] < NEAR_KM).length;
    const nRing = D.closest.length;
    const rings = nRing === 1 ? (ringIdx.length ? "It is ringed." : "The closest of all is not in this group.")
      : ringIdx.length === nRing ? `The ${nRing} closest are ringed.`
      : ringIdx.length ? `${ringIdx.length} of the ${nRing} closest ${one(ringIdx.length, "is", "are")} ringed.` : `None of the ${nRing} closest is in this group.`;
    const noteBox = $("globeNote");
    noteBox.innerHTML =
      `<div>${swatch}<b>${num(shownHere)}</b> ${one(shownHere, "encounter", "encounters")} plotted${outOf}. ` +
      (nearHere === 1 ? (shownHere === 1 ? `It is under ${NEAR_KM} km, so it is drawn larger. ` : `Larger point: the one under ${NEAR_KM} km. `)
        : nearHere && nearHere === shownHere ? `All are under ${NEAR_KM} km, so all are drawn at the larger size. `
        : nearHere ? `Larger points: the ${num(nearHere)} under ${NEAR_KM} km. ` : "") +
      (D.modes.miss_distance_km.data_max >= 1 ? "Points beyond 1 km are drawn smaller and fainter. " : "") +
      (noValue ? `${num(noValue)} with no ${D.modes[state.color].label.toLowerCase()} in the file ${one(noValue, "is", "are")} not drawn. ` : "") +
      `<span class="ring"></span>${rings}</div>` +
      `<div>${colorNote(idx)}</div><div>${frameNote}</div>`;
    // Each note gets width in proportion to its length (within limits), so the three end at about
    // the same height and the globe keeps as much of the card as possible.
    const lens = Array.from(noteBox.children).map((el) => el.textContent.length);
    const mean = lens.reduce((a, b) => a + b, 0) / lens.length;
    lens.forEach((l, k) => noteBox.style.setProperty(`--n${k + 1}`, (Math.min(Math.max(l / mean, 0.75), 1.5)).toFixed(2) + "fr"));
  }

  // ---------------------------------------------------------------- controls
  function seg(label, name, options) {
    return `<div class="ctl"><span class="lbl">${label}</span><div class="seg" role="group" aria-label="${label}">` +
      options.map(([v, t, tip]) => `<button type="button" data-k="${name}" data-v="${v}" title="${esc(tip || "")}" aria-pressed="${state[name] === v}">${esc(t)}</button>`).join("") +
      `</div></div>`;
  }
  function drawControls() {
    let html = "";
    if (D.has_ground) html += seg("Frame", "frame", [
      ["ground", "Over the ground", "Each encounter above the ground point it passed over (TEME turned by Greenwich sidereal time)"],
      ["inertial", "Inertial", "TEME positions as the engine computed them; Earth turns underneath"]]);
    if (modeKeys.length > 1) html += seg("Colour", "color", modeKeys.map((k) => [k, D.modes[k].label, ""]));
    if (D.has_pairs && D.pair_counts.starlink > 0 && D.pair_counts.other > 0) html += seg("Pairs", "pairs", [
      ["all", `All ${num(D.shown)}`, ""],
      ["starlink", `Starlink × Starlink ${num(D.pair_counts.starlink)}`, "Both objects are named STARLINK"],
      ["other", `Other pairs ${num(D.pair_counts.other)}`, "At least one object is not a Starlink"]]);
    $("controls").innerHTML = html + `<div id="hint">Drag to turn · scroll to zoom · hover for details</div>`;
  }
  $("controls").addEventListener("click", (e) => {
    const b = e.target.closest("button[data-k]");
    if (!b) return;
    state[b.dataset.k] = b.dataset.v;
    drawControls(); render();
  });

  // ---------------------------------------------------------------- charts
  const key = (color, text, cls) => `<span class="key"><i class="${cls || ""}" style="${cls ? "border-color" : "background"}:${color}"></i>${text}</span>`;
  const base = (extra) => Object.assign({
    paper_bgcolor: "rgba(0,0,0,0)", plot_bgcolor: "rgba(0,0,0,0)", showlegend: false, barmode: "stack", bargap: 0,
    font: { family: SANS, size: 11.5, color: C.muted }, margin: { l: 52, r: 12, t: 6, b: 38 },
    hoverlabel: { bgcolor: "#0a101c", bordercolor: "rgba(120,160,210,.55)", font: { family: SANS, size: 12, color: C.text }, align: "left" },
  }, extra);
  const axis = (extra) => Object.assign({ gridcolor: C.line, zeroline: false, linecolor: C.lineStrong, ticks: "outside",
    tickcolor: C.lineStrong, ticklen: 3, tickfont: { family: MONO, size: 10.5, color: C.muted },
    title: { font: { size: 11.5, color: C.muted }, standoff: 6 }, automargin: true, fixedrange: true }, extra);
  const cfg = { displayModeBar: false, responsive: true };
  const mid = (edges) => edges.slice(0, -1).map((v, i) => (v + edges[i + 1]) / 2);
  const bandName = (lo, hi) => (lo >= 0 ? `${lo}–${hi}° N` : hi <= 0 ? `${-hi}–${-lo}° S` : `${-lo}° S–${hi}° N`);
  const latTicks = { tickvals: [-90, -60, -30, 0, 30, 60, 90], ticktext: ["90° S", "60° S", "30° S", "0°", "30° N", "60° N", "90° N"] };

  function profile(el, prof, labels, xtitle, yaxis, shapes, annotations, extraTraces, margin) {
    const y = mid(prof.edges), split = !!prof.starlink, traces = [];
    const tip = labels.map((l, i) => split
      ? `<b>${l}</b><br>${num(prof.other[i])} other pairs<br>${num(prof.starlink[i])} Starlink × Starlink` + (prof.even ? `<br>evenly spread: ${num(prof.even[i])}` : "")
      : `<b>${l}</b><br>${num(prof.total[i])} encounters` + (prof.even ? `<br>evenly spread: ${num(prof.even[i])}` : ""));
    const bar = (x, color, text) => ({ type: "bar", orientation: "h", y, x, marker: { color, line: { width: 0 } }, text: text, textposition: "none", hovertemplate: "%{text}<extra></extra>" });
    if (split) { traces.push(bar(prof.other, C.s1, tip)); traces.push(bar(prof.starlink, C.s4, tip)); }
    else traces.push(bar(prof.total, C.s1, tip));
    (extraTraces || []).forEach((t) => traces.push(t));
    Plotly.newPlot(el, traces, base({
      hovermode: "closest", shapes: shapes || [], annotations: annotations || [],
      margin: Object.assign({ l: 52, r: 12, t: 6, b: 38 }, margin || {}),
      xaxis: axis(Object.assign({ title: { text: xtitle, font: { size: 11.5, color: C.muted }, standoff: 6 }, rangemode: "tozero", nticks: 4, tickformat: ",d" },
        Math.max.apply(null, prof.total) < 4 ? { dtick: 1 } : {})),
      yaxis: axis(yaxis),
    }), cfg);
  }

  // Each family's dashed line is labelled once, on its northern line. The label sits just above
  // the line; where that would touch the label above it at the chart's present height it sits
  // just below the line instead, and it is left out if there is no room there either.
  const LAT_TOP = 14, LAT_LABEL_PX = 15;
  function latLabels() {
    const tall = Math.max($("latPlot").getBoundingClientRect().height - LAT_TOP - 40, 60), h = LAT_LABEL_PX * 180 / tall;
    let floor = Infinity;            // the lowest latitude the labels placed so far reach down to
    const out = [];
    D.families.slice().sort((a, b) => b.turn_lat - a.turn_lat).forEach((f) => {
      const above = f.turn_lat + h <= floor;
      if (!above && f.turn_lat > floor) return;
      floor = above ? f.turn_lat : f.turn_lat - h;
      out.push({ xref: "paper", x: 1, xanchor: "right", yref: "y", y: f.turn_lat, yanchor: above ? "bottom" : "top", showarrow: false,
        text: `incl. ${f.inc.toFixed(1)}°`, font: { family: MONO, size: 10.5, color: C.text }, bgcolor: "rgba(10,16,28,.8)", borderpad: 1 });
    });
    return out;
  }

  // latitude
  (function () {
    const L = D.latitude, labels = L.edges.slice(0, -1).map((v, i) => bandName(v, L.edges[i + 1]));
    const shapes = [];
    D.families.forEach((f) => [1, -1].forEach((sgn) => shapes.push({ type: "line", xref: "paper", x0: 0, x1: 1, yref: "y", y0: sgn * f.turn_lat, y1: sgn * f.turn_lat,
      line: { color: "rgba(219,230,245,.55)", width: 1, dash: "dash" } })));
    const notes = latLabels();
    const y = mid(L.edges);
    const even = { type: "scatter", mode: "lines", x: L.even, y, line: { color: C.text, width: 1.5, dash: "dot" }, hoverinfo: "skip" };
    $("latCap").innerHTML = L.caption;
    $("latSub").innerHTML = `${ALL}, per ${D.lat_band_deg}° band. ` +
      (L.starlink ? `${key(C.s1, "other pairs")} ${key(C.s4, "Starlink × Starlink")} ` : "") +
      key(C.text, "evenly spread over the globe", "ln dots") +
      (D.families.length ? " " + key("rgba(219,230,245,.7)", "where an inclination family turns back", "ln dash") : "");
    profile("latPlot", L, labels, `Encounters per ${D.lat_band_deg}° band`, Object.assign({ range: [-90, 90], title: { text: "" } }, latTicks), shapes, notes, [even], { t: LAT_TOP });
  })();

  // altitude
  (function () {
    const A = D.altitude, labels = A.edges.slice(0, -1).map((v, i) => `${num(v)}–${num(A.edges[i + 1])} km`);
    const inRange = A.total.reduce((a, b) => a + b, 0);
    $("altSub").innerHTML = (inRange === D.total ? ALL : `${num(inRange)} of ${num(D.total)} encounters`) +
      `, per ${D.shell_width_km} km shell from ${num(A.edges[0])} to ${num(A.edges[A.edges.length - 1])} km` +
      (A.off_scale ? `; ${esc(A.off_scale)}. ` : ". ") +
      (A.starlink ? `${key(C.s1, "other pairs")} ${key(C.s4, "Starlink × Starlink")}` : "");
    $("altCap").innerHTML = A.caption;
    profile("altPlot", A, labels, `Encounters per ${D.shell_width_km} km shell`, { range: [A.edges[0], A.edges[A.edges.length - 1]], title: { text: "Altitude (km)", font: { size: 11.5, color: C.muted }, standoff: 6 }, tickformat: ",d" });
  })();

  // latitude x altitude
  (function () {
    const G = D.grid, x = mid(G.lat_edges), y = mid(G.alt_edges);
    $("gridCap").innerHTML = G.caption;
    let inGrid = 0; G.counts.forEach((row) => row.forEach((v) => { inGrid += v; }));
    $("gridSub").innerHTML = (inGrid === D.total ? ALL : `The ${num(inGrid)} encounters between ${num(G.alt_edges[0])} and ${num(G.alt_edges[G.alt_edges.length - 1])} km`) +
      `. Colour: encounters per cell, on a logarithmic scale. Empty cells are left blank.` +
      (D.families.length ? " " + key("rgba(219,230,245,.7)", "where an inclination family turns back", "ln dash") : "");
    const z = G.counts.map((row) => row.map((v) => (v > 0 ? Math.log10(v) : null)));
    const text = G.counts.map((row, r) => row.map((v, c) =>
      `<b>${bandName(G.lat_edges[c], G.lat_edges[c + 1])}, ${num(G.alt_edges[r])}–${num(G.alt_edges[r + 1])} km</b><br>${num(v)} ${one(v, "encounter", "encounters")}`));
    let zmax = 0; G.counts.forEach((row) => row.forEach((v) => { if (v > zmax) zmax = v; }));
    const top = Math.max(1, Math.ceil(Math.log10(zmax))), tv = [];
    for (let k = 0; k <= top; k++) tv.push(k);
    // Cell sizes are given outright, so a file with one shell or one band still draws full cells.
    // The scale starts well clear of the card's colour, so a cell with one encounter is not mistaken for a blank.
    Plotly.newPlot("gridPlot", [{ type: "heatmap", x0: x[0], dx: G.lat_edges[1] - G.lat_edges[0], y0: y[0], dy: G.alt_edges[1] - G.alt_edges[0],
      z, text, hovertemplate: "%{text}<extra></extra>", hoverongaps: false,
      zmin: 0, zmax: top, colorscale: [[0, "#1d4170"], [0.35, "#1f5fa8"], [0.65, "#338ced"], [0.85, "#5cc8ff"], [1, "#f2fbff"]],
      colorbar: { thickness: 10, len: 0.9, outlinewidth: 0, tickvals: tv, ticktext: tv.map((k) => num(Math.pow(10, k))),
        tickfont: { family: MONO, size: 10.5, color: C.muted } } }],
      base({ margin: { l: 58, r: 8, t: 6, b: 40 },
        shapes: [].concat.apply([], D.families.map((f) => [1, -1].map((sgn) => ({ type: "line", yref: "paper", y0: 0, y1: 1, xref: "x", x0: sgn * f.turn_lat, x1: sgn * f.turn_lat,
          line: { color: "rgba(219,230,245,.5)", width: 1, dash: "dash" } })))),
        xaxis: axis(Object.assign({ range: [-90, 90], title: { text: "Latitude", font: { size: 11.5, color: C.muted }, standoff: 6 }, showgrid: false }, latTicks)),
        yaxis: axis({ range: [G.alt_edges[0], G.alt_edges[G.alt_edges.length - 1]], title: { text: "Altitude (km)", font: { size: 11.5, color: C.muted }, standoff: 6 }, tickformat: ",d", showgrid: false }) }), cfg);
  })();

  // longitude
  (function () {
    const L = D.longitude;
    if (!L) { $("lonCard").style.display = "none"; $("more").classList.add("two"); return; }
    $("lonCap").innerHTML = L.caption;
    $("lonSub").innerHTML = `${ALL}, per ${D.sector_deg}° sector. ${key(C.s3, "over the ground", "ln")} ${key(C.s2, "inertial frame", "ln dash")} ${key(C.text, "even spread", "ln dots")}`;
    // Step lines that run from edge to edge: one point per sector midpoint, plus one at each end of the axis.
    const n = L.edges.length - 1, x = [L.edges[0]].concat(mid(L.edges), [L.edges[n]]);
    const lonAt = (v) => (v === 0 || Math.abs(v) === 180 ? `${Math.abs(v)}°` : `${Math.abs(v)}° ${v > 0 ? "E" : "W"}`);
    const raAt = (v) => `${((v % 360) + 360) % 360}°`;      // right ascension counts 0 to 360° eastwards
    const sector = (i, ground) => (ground ? `${lonAt(L.edges[i])} to ${lonAt(L.edges[i + 1])} longitude`
      : `right ascension ${raAt(L.edges[i])} to ${i === n - 1 && raAt(L.edges[n]) === "0°" ? "360°" : raAt(L.edges[i + 1])}`);
    const line = (yv, shares, color, dash, ground, name) => {
      const text = yv.map((v, i) => `<b>${name}</b><br>${sector(i, ground)}<br>${shares[i]}% of encounters`);
      return { type: "scatter", mode: "lines", x, y: [yv[0]].concat(yv, [yv[n - 1]]), line: { color, width: 2, dash, shape: "hvh" },
        text: [text[0]].concat(text, [text[n - 1]]), hovertemplate: "%{text}<extra></extra>" };
    };
    // Tick labels: longitude over the ground above, right ascension in the inertial frame below.
    const tv = [-180, -120, -60, 0, 60, 120, 180];
    const tt = tv.map((v) => `${lonAt(v)}<br><span style="color:${C.s2}">${v === 180 ? "180°" : raAt(v)}</span>`);
    Plotly.newPlot("lonPlot", [line(L.ground, L.ground_text, C.s3, "solid", true, "Over the ground"), line(L.inertial, L.inertial_text, C.s2, "dash", false, "Inertial frame")],
      base({ hovermode: "closest", margin: { l: 46, r: 14, t: 6, b: 52 },
        shapes: [{ type: "line", xref: "paper", x0: 0, x1: 1, yref: "y", y0: L.even, y1: L.even, line: { color: C.text, width: 1, dash: "dot" } }],
        xaxis: axis({ range: [-180, 180], tickvals: tv, ticktext: tt,
          title: { text: `Longitude (upper labels) · <span style="color:${C.s2}">right ascension (lower labels)</span>`, font: { size: 11.5, color: C.muted }, standoff: 6 } }),
        yaxis: axis({ rangemode: "tozero", ticksuffix: "%", title: { text: "Share of encounters", font: { size: 11.5, color: C.muted }, standoff: 6 } }) }), cfg);
  })();

  // closest list
  (function () {
    const rows = D.closest;
    $("listTitle").textContent = rows.length === 1 ? "The closest approach" : `The ${rows.length} closest approaches`;
    $("listSub").innerHTML = `<span class="ring"></span>Ringed in white on the globe.` + (P.lon ? " Position is the ground point under the encounter." : "");
    $("listHead").innerHTML = `<tr><th>#</th><th>Objects${P.t ? " · time (UTC)" : ""} · ${P.lon ? "ground point" : "latitude"}</th><th class="num">Miss (km)</th></tr>`;
    $("listBody").innerHTML = rows.map((i, k) => {
      const names = P.names ? `<span class="nb">${esc(P.names[P.n1[i]])}</span> × <span class="nb">${esc(P.names[P.n2[i]])}</span>` : (P.id1 ? `${P.id1[i] == null ? "no id" : P.id1[i]} × ${P.id2[i] == null ? "no id" : P.id2[i]}` : "Encounter");
      const where = P.lon ? `${latText(P.lat[i])}, ${lonText(P.lon[i])}` : latText(P.lat[i]);
      const meta = (P.t ? utc(P.t[i]).slice(0, 16) + " · " : "") + where;
      return `<tr><td class="t">${k + 1}</td><td>${names}<div class="meta">${meta}</div></td><td class="num">${P.miss[i].toFixed(3)}</td></tr>`;
    }).join("");
  })();

  drawControls();
  render();

  // Keep every chart the size of its box when the layout around it changes.
  if (window.ResizeObserver) {
    let pending = 0;
    const watch = new ResizeObserver((entries) => entries.forEach((e) => {
      if (!e.target.data) return;
      Plotly.Plots.resize(e.target);
      if (e.target.id === "globe") { clearTimeout(pending); pending = setTimeout(refit, 150); }
      if (e.target.id === "latPlot" && D.families.length) Plotly.relayout(e.target, { annotations: latLabels() });
    }));
    ["globe", "latPlot", "altPlot", "gridPlot", "lonPlot"].forEach((id) => watch.observe($(id)));
  }
})();
</script>
</body>
</html>
"""


def plotly_script(cdn: bool) -> str:
    """The plotly.js library: inlined so the page opens offline, or a CDN tag."""
    from plotly.offline import get_plotlyjs, get_plotlyjs_version

    if cdn:
        return (
            f'<script src="https://cdn.plot.ly/plotly-{get_plotlyjs_version()}.min.js" '
            'charset="utf-8"></script>'
        )
    return '<script type="text/javascript">' + get_plotlyjs() + "</script>"


def build_page(payload: dict, cdn: bool = False) -> str:
    data = json.dumps(payload, separators=(",", ":"), allow_nan=False, ensure_ascii=False)
    data = data.replace("</", "<\\/")       # safe inside a <script> element
    page = PAGE.replace("__SOURCE__", html.escape(SOURCE_LINE))
    return page.replace("__PLOTLY__", plotly_script(cdn), 1).replace("__DATA__", data, 1)


# --------------------------------------------------------------------------- #
# Command line
# --------------------------------------------------------------------------- #
def non_negative_int(text: str) -> int:
    try:
        value = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a whole number") from None
    if value < 0:
        raise argparse.ArgumentTypeError("must be 0 (plot all) or a positive number")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="visualize",
        description="Render flagged conjunctions as an interactive 3D globe with companion charts.",
    )
    parser.add_argument(
        "--input", default="conjunction_alerts.csv",
        help="Alert CSV to read (default: conjunction_alerts.csv).",
    )
    parser.add_argument(
        "--output", default="index.html",
        help="HTML file to write (default: index.html).",
    )
    parser.add_argument(
        "--limit", type=non_negative_int, default=15000,
        help="Plot only the closest N encounters on the globe; 0 plots all. Large "
             "values make the page slow to open. The charts always use every "
             "encounter (default: 15000).",
    )
    parser.add_argument(
        "--color-by", default="miss_distance_km", choices=COLOR_CHOICES,
        help="Column the points are coloured by when the page opens; the page "
             "can switch between them (default: miss_distance_km).",
    )
    parser.add_argument(
        "--cdn", action="store_true",
        help="Load plotly.js from a CDN instead of inlining it. Shrinks the "
             "page by about 4.5 MB, but it then needs a network to open.",
    )
    parser.add_argument(
        "--catalog", default=str(DEFAULT_CATALOG),
        help="Cached catalogue JSON, read only for the objects' inclinations "
             "(default: data/latest_catalog.json; the page works without it).",
    )
    parser.add_argument(
        "--summary", default=None,
        help="Run summary JSON for the window and threshold (default: each "
             "logs/run_summary_*.json, newest first; one is used only if its "
             "encounter count and window match the alert file).",
    )
    parser.add_argument(
        "--open", action="store_true",
        help="Open the rendered page in a browser when done.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    source = Path(args.input)
    frame, rows_in_file, notes = load_alerts(source)
    frame, more_notes = enrich(frame)
    notes += more_notes
    for note in notes:
        print(f"Note: {note}")
    total_rows = len(frame)

    shown = frame
    if args.limit and total_rows > args.limit:
        shown = frame.nsmallest(args.limit, "miss_distance_km")
        print(
            f"Plotting the closest {len(shown):,} of {total_rows:,} encounters "
            f"(raise with --limit, or --limit 0 for all)."
        )

    tca_range = (
        (float(frame["unix_s"].min()), float(frame["unix_s"].max()))
        if "unix_s" in frame.columns else None
    )
    summary = load_run_summary(
        Path(args.summary) if args.summary else None, rows_in_file, tca_range)
    inclinations = load_inclinations(Path(args.catalog))
    payload = build_payload(frame, shown, args.color_by, source, summary, inclinations, notes)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    # Inlining plotly.js keeps the page working offline and behind a firewall,
    # at the cost of a few MB; --cdn trades that for a much smaller file.
    output.write_text(build_page(payload, cdn=args.cdn), encoding="utf-8")

    size_mb = output.stat().st_size / (1024 * 1024)
    print(f"Wrote {output} ({size_mb:.1f} MB, {count(len(shown), 'point')}).")

    if args.open:
        import webbrowser

        webbrowser.open(output.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
