"""Animated 3D orbital playback with play/pause, a scrub timeline and live counters.

Where ``visualize.py`` plots *where* conjunctions happen as a static cloud,
this renders the catalog actually moving: objects propagate along their orbits
frame by frame, and close approaches flash as they occur.

    python simulate.py --open
    python simulate.py --objects 2000 --minutes 95 --frames 200 --open
    python simulate.py --threshold 5 --open        # operational threshold

Every frame is precomputed with the same vectorized SGP4 engine the pipeline
uses, and every close approach is found by the same ``detect_pairs`` screen and
then, as in the pipeline, resolved with SGP4 itself (``refine_tca``): the time,
miss distance, relative speed, altitude and position on the page are SGP4
values at the closest approach, not the screen's straight-line estimate. The
page only replays the positions (between frames each dot follows the curve
through its four nearest computed positions, and the build measures how far
that is from SGP4) -- it does no orbital mechanics of its own.
Every number and sentence on the page is filled in from the run at build time.

The page is a single standalone file in the console's house style: three.js
and the coastline outlines are inlined from ``web/vendor/``, so it opens from
disk with no server and no internet.

Frames are drawn in the engine's inertial frame (TEME). The Earth is therefore
turned under the orbits by Greenwich Mean Sidereal Time, about 0.25 degrees a
minute, so the coastlines stay under the right objects for the whole run.

For checks and screenshots, open the page with ``#hooks`` after the file name:
it then exposes ``window.SIM`` (seek, select, play, pause) in the console.

Frame budget matters: the page holds ``objects x frames x 3`` floats in memory.
The defaults (1,200 objects, 150 frames) stay comfortable in a browser; pushing
far past that makes the page sluggish regardless of how fast the physics was.
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree
from sgp4.api import jday

import config
from ingestion import load_catalog
from logger import get_logger
from propagation import PropagationEngine, build_time_grid, refine_tca
from spatial_index import detect_pairs, required_screening_radius

log = get_logger("simulate")

VENDOR_DIR = config.BASE_DIR / "web" / "vendor"
THREE_CDN_URL = "https://cdn.jsdelivr.net/npm/three@0.149.0/build/three.min.js"

# Space-Track's sharing policy allows basic SSA data (element sets, SATCAT, decay
# data) and analysis based on it to be shared only with a citation of the source.
SOURCE_LINE = "Orbital data: U.S. Space Command, via Space-Track.org"

# The closest approach of each pair is searched for with SGP4 to this fineness.
# Near the closest point the separation changes very little with time: at
# 15 km/s a timing error of 0.0001 s is 1.5 m along the track, which changes
# a 0.1 km miss distance by about a centimetre, far below the two decimals
# the page shows.
CHECK_TOLERANCE_SECONDS = 0.0001

# Two passes of the same pair that SGP4 resolves to within this many seconds of
# each other are one pass, found from two different steps of the screen.
SAME_PASS_SECONDS = 1.0

# Around a close approach the separation of the pair is hypot(miss distance,
# relative speed x time from the pass) for as long as the two paths are near
# enough to straight. The build measures for how many whole seconds that stays
# within this of SGP4: a tenth of the last digit of a separation shown to
# 0.01 km. It is looked for no further out than the second figure.
LINE_TOLERANCE_KM = 0.001
LINE_MAX_SECONDS = 30

# Object types in the order the page colours them (payload, rocket body,
# debris, other), matching the console.
TYPE_CODES = {"PAYLOAD": 0, "ROCKET BODY": 1, "DEBRIS": 2}


def gmst_rad(julian_date_ut1: float) -> float:
    """Greenwich Mean Sidereal Time (IAU 1982), in radians within [0, 2 pi).

    This is the angle from the TEME x axis (the mean equinox) to the Greenwich
    meridian, measured eastward, so rotating an Earth-fixed point about +z by
    this angle gives its TEME position. Same formula as ``sgp4``'s ``gstime``.
    """
    t = (julian_date_ut1 - 2451545.0) / 36525.0
    seconds = (
        67310.54841
        + (876600.0 * 3600.0 + 8640184.812866) * t
        + 0.093104 * t * t
        - 6.2e-6 * t * t * t
    )
    return math.radians((seconds % 86400.0) / 240.0) % (2.0 * math.pi)


def decode_land(path: Path) -> list[list[list[float]]]:
    """Decode the world-atlas TopoJSON land layer into lon/lat rings."""
    topo = json.loads(path.read_text(encoding="utf-8"))
    sx, sy = topo["transform"]["scale"]
    tx, ty = topo["transform"]["translate"]

    arcs: list[list[list[float]]] = []
    for arc in topo["arcs"]:
        x = y = 0
        points = []
        for dx, dy in arc:  # delta-encoded, quantized
            x += dx
            y += dy
            points.append([round(x * sx + tx, 2), round(y * sy + ty, 2)])
        arcs.append(points)

    def ring(indices: list[int]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in indices:
            pts = arcs[i] if i >= 0 else arcs[~i][::-1]
            out.extend(pts if not out else pts[1:])
        return out

    rings: list[list[list[float]]] = []
    for geom in topo["objects"]["land"]["geometries"]:
        polys = geom["arcs"] if geom["type"] == "MultiPolygon" else [geom["arcs"]]
        for poly in polys:
            rings.extend(ring(r) for r in poly)
    return rings


def _launch_year(tle_line1: str) -> int | None:
    """Launch year from the international designator in TLE line 1."""
    try:
        yy = int(tle_line1[9:11])
    except (ValueError, IndexError):
        return None
    return 1900 + yy if yy >= 57 else 2000 + yy


def select_objects(n_objects: int, sample: str) -> tuple[list, int]:
    """Pick the objects to animate and count the catalogue they come from.

    ``first`` keeps the first ``n_objects`` in catalogue order (lowest NORAD
    numbers), as this script always has. ``spread`` takes them evenly spaced
    across the whole catalogue, which gives a mix closer to today's LEO.
    """
    catalog = load_catalog(max_objects=0)  # 0 = no limit: needed for the total
    total = len(catalog)
    if n_objects <= 0 or n_objects >= total:
        return catalog, total
    if sample == "spread":
        picks = np.unique(np.round(np.linspace(0, total - 1, n_objects)).astype(int))
        return [catalog[int(k)] for k in picks], total
    return catalog[:n_objects], total


def merge_detections(
    raw: dict[tuple[int, int], list[dict]],
    step_seconds: float,
    span_seconds: float | None = None,
) -> list[dict]:
    """Collapse per-step detections into one entry per pass of a pair.

    ``detect_pairs`` reports a pair in every step where its (clipped) closest
    approach is under the threshold, so a slow pass, or one that falls near a
    step boundary, shows up in two or more consecutive steps. Each run of
    consecutive steps is one pass; its tightest detection is the screen's
    estimate of the closest approach.

    With ``span_seconds`` given, passes whose estimated closest approach falls
    before the first frame or after the last are dropped. ``simulate`` leaves
    it out and applies that test to the SGP4 time instead (``resolve_passes``).
    """
    passes: list[dict] = []
    for (i, j), hits in raw.items():
        hits.sort(key=lambda h: h["frame"])
        run = [hits[0]]
        runs = [run]
        for hit in hits[1:]:
            if hit["frame"] - run[-1]["frame"] <= 1:
                run.append(hit)
            else:
                run = [hit]
                runs.append(run)
        for run in runs:
            best = min(run, key=lambda h: h["miss"])
            t = best["frame"] * step_seconds + best["offset"]
            if span_seconds is None or 0.0 <= t <= span_seconds:
                passes.append({"i": i, "j": j, "t": t, **best})
    passes.sort(key=lambda e: e["t"])
    return passes


def sgp4_closest_approach(
    obj_a, obj_b, coarse: datetime, window_minutes: float
) -> dict | None:
    """Closest approach of one pair near ``coarse``, from SGP4 itself.

    ``refine_tca`` finds the time; both objects are then evaluated with SGP4
    at that instant, and every figure returned comes from those two state
    vectors: the separation, the relative speed, and the midpoint with its
    altitude (above the same spherical Earth the engine uses).

    ``refine_tca`` searches ``window_minutes`` either side of ``coarse``. If
    the search ends at the edge of that window the separation was still
    falling there, so what it found is not a closest approach; the window is
    then doubled, twice at most. Returns ``None`` when no closest approach is
    found that way or SGP4 cannot place one of the objects.
    """
    tca = None
    for _ in range(3):
        found, _, _ = refine_tca(
            obj_a, obj_b, coarse,
            window_minutes=window_minutes,
            tolerance_seconds=CHECK_TOLERANCE_SECONDS,
        )
        from_edge = window_minutes * 60.0 - abs((found - coarse).total_seconds())
        if from_edge > 2.0 * CHECK_TOLERANCE_SECONDS:
            tca = found
            break
        window_minutes *= 2.0
    if tca is None:
        return None
    jd, fr = jday(
        tca.year, tca.month, tca.day, tca.hour, tca.minute,
        tca.second + tca.microsecond / 1e6,
    )
    err_a, r_a, v_a = obj_a.satrec.sgp4(jd, fr)
    err_b, r_b, v_b = obj_b.satrec.sgp4(jd, fr)
    if err_a != 0 or err_b != 0:
        return None
    r_a, r_b = np.asarray(r_a, dtype=float), np.asarray(r_b, dtype=float)
    midpoint = 0.5 * (r_a + r_b)
    values = {
        "tca": tca,
        "miss": float(np.linalg.norm(r_a - r_b)),
        "rel": float(np.linalg.norm(np.subtract(v_a, v_b))),
        "alt": float(np.linalg.norm(midpoint) - config.EARTH_RADIUS_KM),
        "xyz": [float(v) for v in midpoint],
    }
    if not all(math.isfinite(v) for v in (values["miss"], values["rel"], values["alt"])):
        return None
    return values


def resolve_passes(
    passes: list[dict],
    objects: list,
    start: datetime,
    step_minutes: float,
    span_seconds: float,
    threshold_km: float,
    min_rel_speed_kms: float,
) -> tuple[list[dict], dict]:
    """Replace the screen's estimate of each pass with SGP4 values.

    The screen assumes straight-line relative motion within a step, which
    puts the altitude up to about 1.5 km too high at the default step and the
    miss distance a few metres out. The pipeline lets SGP4 supersede that
    estimate for its closest encounters (``main.py``, stage 5); this does the
    same for every pass on the page.

    Returns the close approaches to show, ordered by time, and what was set
    aside: passes whose closest point is outside the run, passes SGP4 puts
    beyond the threshold or below the co-orbiting speed, and passes that could
    not be evaluated (those keep the screen's estimate and are counted).
    """
    stats = {"outside": 0, "over": 0, "slow": 0, "same": 0, "unresolved": 0,
             "worst_km": None, "resolved": 0}
    kept: list[dict] = []
    for item in passes:
        enc = dict(item)
        enc["screen_miss"] = enc["miss"]
        enc["sgp4"] = False
        try:
            found = sgp4_closest_approach(
                objects[enc["i"]], objects[enc["j"]],
                start + timedelta(seconds=enc["t"]), step_minutes,
            )
        except Exception as exc:  # one bad element set must not stop the build
            log.warning("SGP4 closest approach failed for pair %d/%d (%s).",
                        enc["i"], enc["j"], exc)
            found = None
        if found is not None:
            enc.update(
                t=(found["tca"] - start).total_seconds(), miss=found["miss"],
                rel=found["rel"], alt=found["alt"], xyz=found["xyz"], sgp4=True,
            )
        if not 0.0 <= enc["t"] <= span_seconds:
            stats["outside"] += 1
        elif enc["miss"] > threshold_km:
            stats["over"] += 1
        elif min_rel_speed_kms > 0 and enc["rel"] < min_rel_speed_kms:
            stats["slow"] += 1
        else:
            kept.append(enc)

    # Two steps that are not neighbours can lead SGP4 to the same pass.
    kept.sort(key=lambda e: (e["i"], e["j"], e["t"]))
    shown: list[dict] = []
    for enc in kept:
        last = shown[-1] if shown else None
        if (last and (last["i"], last["j"]) == (enc["i"], enc["j"])
                and enc["t"] - last["t"] < SAME_PASS_SECONDS):
            stats["same"] += 1
            if enc["miss"] < last["miss"]:
                shown[-1] = enc
            continue
        shown.append(enc)
    shown.sort(key=lambda e: e["t"])

    for enc in shown:
        if enc["sgp4"]:
            stats["resolved"] += 1
            stats["worst_km"] = max(
                stats["worst_km"] or 0.0, abs(enc["miss"] - enc["screen_miss"])
            )
        else:
            stats["unresolved"] += 1
    return shown, stats


def between_frames(positions: np.ndarray, frame: int, part: float) -> tuple[np.ndarray, np.ndarray]:
    """Where the page puts every object ``part`` of the way from ``frame`` to the next.

    This is the rule of ``locate`` in the page's script, kept in step with it
    so the build can measure it. A straight line between two frames cuts
    inside the orbit (about 1.3 km too low halfway through a 38 s step), so
    the page uses the cubic through the four nearest computed positions.
    Where there are not four (fewer than four frames, or SGP4 gave no position
    for one of them) it uses the straight line, put back at the distance from
    the Earth's centre interpolated between the two frames.

    ``positions`` is ``[frames, objects, 3]``. Returns the ``[objects, 3]``
    positions and a mask of the objects placed with the cubic.
    """
    n_frames = positions.shape[0]
    p0 = positions[frame].astype(np.float64)
    p1 = positions[frame + 1].astype(np.float64)
    line = p0 + (p1 - p0) * part
    r0, r1 = np.linalg.norm(p0, axis=1), np.linalg.norm(p1, axis=1)
    with np.errstate(invalid="ignore", divide="ignore"):
        placed = line * ((r0 + (r1 - r0) * part) / np.linalg.norm(line, axis=1))[:, None]
    curved = np.zeros(positions.shape[1], dtype=bool)
    if n_frames >= 4:
        first = min(max(frame - 1, 0), n_frames - 4)
        u = frame + part - first
        weights = (
            -(u - 1) * (u - 2) * (u - 3) / 6, u * (u - 2) * (u - 3) / 2,
            -u * (u - 1) * (u - 3) / 2, u * (u - 1) * (u - 2) / 6,
        )
        curve = sum(w * positions[first + k].astype(np.float64) for k, w in enumerate(weights))
        curved = np.isfinite(curve).all(axis=1) & np.isfinite(line).all(axis=1)
        placed[curved] = curve[curved]
    return placed, curved


def interpolation_check(
    engine: PropagationEngine, grid, positions: np.ndarray,
    encounters: list[dict], step_seconds: float,
) -> dict:
    """How far the page's positions between frames are from SGP4.

    The page shows live readouts between computed frames (an object's
    altitude, the separation of the selected pair), so it has to know how
    good its positions are there. Halfway through every step, where the
    interpolation is at or near its worst, every object is evaluated with
    SGP4 and compared with ``between_frames``. The page takes the number of
    digits it shows from these figures and quotes the first one in its notes.
    """
    n_frames, n_objects = positions.shape[0], positions.shape[1]
    check = {"pos_km": 0.0, "alt_km": 0.0, "sep_km": 0.0, "samples": 0, "straight": 0}
    if n_frames < 2:
        return check
    pair_i = np.array([e["i"] for e in encounters], dtype=int)
    pair_j = np.array([e["j"] for e in encounters], dtype=int)
    half_step = 0.5 * step_seconds / 86400.0
    block = max(1, 400_000 // n_objects)  # steps per SGP4 call, to bound memory
    for lo in range(0, n_frames - 1, block):
        hi = min(lo + block, n_frames - 1)
        errors, truth, _ = engine.sat_array.sgp4(grid.jd[lo:hi], grid.fr[lo:hi] + half_step)
        for frame in range(lo, hi):
            exact = truth[:, frame - lo, :]
            shown, curved = between_frames(positions, frame, 0.5)
            ok = (errors[:, frame - lo] == 0) & np.isfinite(shown).all(axis=1)
            if not ok.any():
                continue
            check["samples"] += int(ok.sum())
            check["straight"] += int((ok & ~curved).sum())
            check["pos_km"] = max(
                check["pos_km"], float(np.linalg.norm(shown[ok] - exact[ok], axis=1).max())
            )
            check["alt_km"] = max(check["alt_km"], float(np.abs(
                np.linalg.norm(shown[ok], axis=1) - np.linalg.norm(exact[ok], axis=1)
            ).max()))
            both = ok[pair_i] & ok[pair_j]
            if both.any():
                a, b = pair_i[both], pair_j[both]
                check["sep_km"] = max(check["sep_km"], float(np.abs(
                    np.linalg.norm(shown[a] - shown[b], axis=1)
                    - np.linalg.norm(exact[a] - exact[b], axis=1)
                ).max()))
    return check


def straight_line_window(encounters: list[dict], objects: list, start: datetime) -> int:
    """Whole seconds either side of a pass for which a straight line gives the separation.

    A build with few frames cannot show the separation of the selected pair
    from its dots: they are tens of km from SGP4 between frames, so the
    readout is rounded to tens or hundreds of km, which says nothing in the
    seconds around a pass with a miss distance of a few km. There the page
    uses ``hypot(miss, rel * dt)`` instead, from the SGP4 miss distance and
    relative speed it already shows. This measures how long that holds: every
    close approach is evaluated with SGP4 one second, two seconds, ... before
    and after its pass, and the answer is the last whole second at which all
    of them are within ``LINE_TOLERANCE_KM`` of the straight line (0 if not
    even the first, or if no close approach has SGP4 values).
    """
    resolved = [e for e in encounters if e["sgp4"]]
    if not resolved:
        return 0
    for seconds in range(1, LINE_MAX_SECONDS + 1):
        for enc in resolved:
            # the values as the page gets them (see build_payload)
            t, miss, rel = round(enc["t"], 6), round(enc["miss"], 6), round(enc["rel"], 6)
            for dt in (-seconds, seconds):
                when = start + timedelta(seconds=t + dt)
                jd, fr = jday(
                    when.year, when.month, when.day, when.hour, when.minute,
                    when.second + when.microsecond / 1e6,
                )
                err_a, r_a, _ = objects[enc["i"]].satrec.sgp4(jd, fr)
                err_b, r_b, _ = objects[enc["j"]].satrec.sgp4(jd, fr)
                if err_a != 0 or err_b != 0:
                    return seconds - 1
                exact = float(np.linalg.norm(np.subtract(r_a, r_b)))
                if not abs(math.hypot(miss, rel * dt) - exact) <= LINE_TOLERANCE_KM:
                    return seconds - 1
    return LINE_MAX_SECONDS


def pairs_within(positions: np.ndarray, valid: np.ndarray, radius_km: float) -> int:
    """How many pairs of live objects are within ``radius_km`` at one instant."""
    live = np.flatnonzero(valid)
    if live.size < 2:
        return 0
    tree = cKDTree(np.ascontiguousarray(positions[live]))
    return int(tree.query_pairs(r=radius_km, output_type="ndarray").shape[0])


def simulate(
    n_objects: int,
    minutes: float,
    n_frames: int,
    threshold_km: float,
    min_rel_speed_kms: float,
    sample: str = "first",
    start: datetime | None = None,
) -> dict:
    """Propagate a subset of the catalog and find the close approaches.

    Returns the per-frame positions, the distinct encounters, and the
    screening statistics shown in the on-screen counters.
    """
    objects, catalog_total = select_objects(n_objects, sample)
    if len(objects) < 2:
        raise SystemExit("Need at least two objects to simulate.")

    engine = PropagationEngine(objects)
    step_minutes = minutes / n_frames
    step_seconds = step_minutes * 60.0
    # The run starts on a whole second, so the UTC stamps and the T+ clock on
    # the page, which both show whole seconds, always agree.
    start = (start or datetime.now(timezone.utc)).replace(microsecond=0)
    grid = build_time_grid(start=start, hours=minutes / 60.0, step_minutes=step_minutes)

    log.info(
        "Propagating %d objects across %d %s (%.2f min steps, %.0f min span).",
        len(engine), len(grid), "frame" if len(grid) == 1 else "frames",
        step_minutes, minutes,
    )
    result = engine.propagate(grid)
    n_steps = result.n_steps
    span_seconds = (n_steps - 1) * step_seconds
    # One frame is one instant: there is no step to screen across, so the page
    # then only counts the pairs that are inside the radius at that instant.
    single_instant = n_steps < 2
    screening_radius = (
        threshold_km if single_instant
        else required_screening_radius(threshold_km, step_minutes)
    )

    raw: dict[tuple[int, int], list[dict]] = defaultdict(list)
    slow: set[tuple[int, int]] = set()  # pairs the co-orbiting filter removed
    raw_detections = 0
    live_counts: list[int] = []
    brute_force: list[int] = []
    candidates: list[int] = []
    for step in range(n_steps):
        pos, vel, valid = result.step(step)

        # What the spatial index saves, counted exactly: a brute-force screen
        # would test every pair of live objects; the KD-tree hands the exact
        # closest-approach calculation only the pairs inside the bracketing
        # radius. This repeats stage 1 of detect_pairs with the same radius.
        n_live = int(np.count_nonzero(valid))
        live_counts.append(n_live)
        brute_force.append(n_live * (n_live - 1) // 2)
        candidates.append(pairs_within(pos, valid, screening_radius))
        if single_instant:
            continue

        # The screen runs without its co-orbiting filter and the filter is
        # applied below with the same test (relative speed >= the minimum), so
        # the page can say how many pairs the filter removed in this run.
        detection = detect_pairs(
            pos, vel, valid,
            threshold_km=threshold_km,
            min_rel_speed_kms=0.0,
            step_minutes=step_minutes,
        )

        for k in range(len(detection)):
            i, j = int(detection.index_i[k]), int(detection.index_j[k])
            if min_rel_speed_kms > 0 and detection.rel_speed_kms[k] < min_rel_speed_kms:
                slow.add((min(i, j), max(i, j)))
                continue
            raw_detections += 1
            raw[(min(i, j), max(i, j))].append(
                {
                    "frame": step,
                    "offset": float(detection.tca_offset_s[k]),
                    "miss": float(detection.miss_km[k]),
                    "rel": float(detection.rel_speed_kms[k]),
                    "alt": float(detection.altitude_km[k]),
                    "xyz": [float(v) for v in detection.midpoint_km[k]],
                }
            )

    slow_pairs = len(slow - set(raw))

    # The screen assumes straight-line relative motion inside a step. Every
    # pass it finds is resolved with SGP4 itself, and the page shows those
    # values; it also states how far the screen's estimate was from them.
    passes = merge_detections(raw, step_seconds)
    encounters, resolved = resolve_passes(
        passes, objects, start, step_minutes, span_seconds,
        threshold_km, min_rel_speed_kms,
    )

    # How old the element sets are when the run starts. SGP4 is only good
    # near the epoch of the elements, so the page states this and warns when
    # --start has been set far from it.
    start_ages = sorted(
        (start - epoch).total_seconds() / 86400.0
        for epoch in (o.epoch_datetime for o in objects)
        if epoch is not None
    )
    epoch_age_days = (
        {
            "min": start_ages[0],
            "median": float(np.median(start_ages)),
            "max": start_ages[-1],
        }
        if start_ages
        else None
    )

    positions = np.transpose(result.positions, (1, 0, 2)).astype(np.float32)
    positions[~result.valid.T] = np.nan
    interp = interpolation_check(engine, grid, positions, encounters, step_seconds)
    interp["line_s"] = straight_line_window(encounters, objects, start)
    interp["line_km"] = LINE_TOLERANCE_KM

    gmst = np.unwrap([gmst_rad(float(jd) + float(fr)) for jd, fr in zip(grid.jd, grid.fr)])

    return {
        "objects": objects,
        "engine": engine,
        "positions": positions,  # [frames, objects, 3] TEME km, NaN where SGP4 failed
        "gmst": gmst,
        "encounters": encounters,
        "raw_detections": raw_detections,
        "slow_pairs": slow_pairs,
        "passes": len(passes) - resolved["same"],
        "passes_same": resolved["same"],
        "passes_outside": resolved["outside"],
        "passes_over": resolved["over"],
        "passes_slow": resolved["slow"],
        "unresolved": resolved["unresolved"],
        "single_instant": single_instant,
        "epoch_age_days": epoch_age_days,
        "total_detected": len(encounters),
        "live_counts": live_counts,
        "brute_force": brute_force,
        "candidates": candidates,
        "catalog_total": catalog_total,
        "screening_radius_km": screening_radius,
        "worst_check_km": resolved["worst_km"],
        "interp": interp,
        "n_objects": len(engine),
        "n_frames": n_steps,
        "step_minutes": step_minutes,
        "step_seconds": step_seconds,
        "span_seconds": span_seconds,
        "start": start,
        "sample": sample,
    }


def polar_statistics(
    positions: np.ndarray, encounters: list[dict], latitude_deg: float = 60.0
) -> dict | None:
    """How concentrated the close approaches are towards the poles.

    Latitude here is geocentric, from the inertial z coordinate, which lies
    along the Earth's rotation axis whatever the time. The page mentions the
    concentration only when these numbers show one.

    ``crowding_share`` is what crowding alone would give: if the rate of close
    approaches in a region grows with the square of the number of objects in
    it divided by its size, and the band above ``latitude_deg`` and the rest of
    the globe are each treated as evenly filled, this is the share of close
    approaches that would fall in the band. The page names crowding as a
    likely cause only when this estimate is close to the share observed.
    """
    if not encounters:
        return None
    sin_limit = math.sin(math.radians(latitude_deg))
    mid = np.array([e["xyz"] for e in encounters], dtype=float)
    enc_high = np.abs(mid[:, 2]) / np.linalg.norm(mid, axis=1) >= sin_limit

    with np.errstate(invalid="ignore"):
        sin_lat = np.abs(positions[:, :, 2]) / np.linalg.norm(positions, axis=2)
    seen = np.isfinite(sin_lat)
    high = seen & (sin_lat >= sin_limit)
    area_share = 1.0 - sin_limit  # of a sphere's surface, both caps
    time_share = float(high.sum() / max(1, seen.sum()))
    in_band = time_share**2 / area_share
    elsewhere = (1.0 - time_share) ** 2 / (1.0 - area_share)
    return {
        "lat_deg": latitude_deg,
        "enc_count": int(enc_high.sum()),
        "enc_share": float(enc_high.mean()),
        "area_share": area_share,
        "time_share": time_share,
        "crowding_share": in_band / (in_band + elsewhere),
        "objects_reaching": int(high.any(axis=0).sum()),
    }


def build_payload(
    sim: dict, threshold_km: float, min_rel_speed_kms: float, frame_ms: int
) -> dict:
    """Everything the page shows, as one JSON-serialisable dictionary."""
    objects = sim["objects"]
    engine = sim["engine"]
    encounters = sim["encounters"]
    operational_km = config.CONJUNCTION_THRESHOLD_KM

    types = [TYPE_CODES.get(t.upper(), 3) for t in engine.types]
    type_counts = [types.count(code) for code in range(4)]
    launch_years = [y for y in (_launch_year(o.tle_line1) for o in objects) if y]
    periods = [1440.0 / o.mean_motion for o in objects if o.mean_motion > 0]
    norad = [int(v) for v in engine.norad_ids]
    start = sim["start"]

    land = None
    land_path = VENDOR_DIR / "land-110m.json"
    if land_path.exists():
        try:
            land = decode_land(land_path)
        except (ValueError, KeyError, OSError) as exc:
            log.warning("Could not read %s (%s); drawing the globe without land.",
                        land_path.name, exc)

    meta = {
        "start_ms": int(round(start.timestamp() * 1000)),
        "step_s": sim["step_seconds"],
        "n_frames": sim["n_frames"],
        "n_objects": sim["n_objects"],
        "catalog_total": sim["catalog_total"],
        "leo_ceiling_km": config.LEO_ALTITUDE_CEILING_KM,
        "max_epoch_age_days": config.MAX_EPOCH_AGE_DAYS,
        "exclude_deep_space": bool(config.EXCLUDE_DEEP_SPACE),
        "sample": sim["sample"],
        "norad_min": min(norad),
        "norad_max": max(norad),
        "launch_year_min": min(launch_years) if launch_years else None,
        "launch_year_max": max(launch_years) if launch_years else None,
        "starlink": sum(1 for name in engine.names if name.upper().startswith("STARLINK")),
        "median_period_min": float(np.median(periods)) if periods else None,
        "type_counts": type_counts,
        "threshold_km": threshold_km,
        "operational_km": operational_km,
        "min_rel_speed_km_s": min_rel_speed_kms,
        "max_rel_speed_km_s": config.MAX_RELATIVE_SPEED_KM_S,
        "screening_radius_km": sim["screening_radius_km"],
        "frame_ms": frame_ms,
        "earth_radius_km": config.EARTH_RADIUS_KM,
        "raw_detections": sim["raw_detections"],
        "slow_pairs": sim["slow_pairs"],
        "passes": sim["passes"],
        "passes_same": sim["passes_same"],
        "passes_outside": sim["passes_outside"],
        "passes_over": sim["passes_over"],
        "passes_slow": sim["passes_slow"],
        "unresolved": sim["unresolved"],
        "worst_check_km": sim["worst_check_km"],
        "interp": sim["interp"],
        "epoch_age_days": sim["epoch_age_days"],
        "polar": polar_statistics(sim["positions"], encounters),
    }
    return {
        "meta": meta,
        "names": list(engine.names),
        "norad": norad,
        "types": types,
        "pos": base64.b64encode(sim["positions"].astype("<f4").tobytes()).decode("ascii"),
        "gmst": [round(float(g), 7) for g in sim["gmst"]],
        "live": sim["live_counts"],
        "brute": sim["brute_force"],
        "cand": sim["candidates"],
        "enc": [
            {
                "i": e["i"], "j": e["j"],
                # more decimals than the page shows, so that rounding here and
                # again in the browser cannot change a digit on screen (the
                # time to the microsecond: a pair closing at 15 km/s moves
                # 7 m in half a millisecond, which shows in "separation now")
                "t": round(e["t"], 6),
                "miss": round(e["miss"], 6),
                "rel": round(e["rel"], 6),
                "alt": round(e["alt"], 4),
                "p": [round(v, 3) for v in e["xyz"]],
                "sgp4": bool(e["sgp4"]),
            }
            for e in encounters
        ],
        "land": land,
    }


def _script_safe(text: str) -> str:
    """Keep inlined text from closing its own <script> element."""
    return text.replace("</", "<\\/")


def render_page(payload: dict, cdn: bool = False) -> str:
    """Fill the page template with the run's data and the 3D library."""
    if cdn:
        three_tag = f'<script src="{THREE_CDN_URL}"></script>'
    else:
        three_path = VENDOR_DIR / "three.min.js"
        if not three_path.exists():
            raise SystemExit(
                f"{three_path} is missing. Restore web/vendor/ or pass --cdn to "
                "load three.js from a CDN instead."
            )
        three_tag = "<script>" + _script_safe(three_path.read_text(encoding="utf-8")) + "</script>"

    data = _script_safe(json.dumps(payload, separators=(",", ":"), allow_nan=False))
    page = PAGE_TEMPLATE.replace("__SOURCE_LINE__", SOURCE_LINE)
    if SOURCE_LINE not in page:
        # Space-Track's terms require the citation wherever the data is shown.
        raise SystemExit("The page template has lost its data source line.")
    page = page.replace("/*__DATA__*/", data)
    return page.replace("<!--__THREE__-->", three_tag)


PAGE_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Orbital Sentinel Playback</title>
<style>
  :root {
    --bg: #04060b;
    --panel: rgba(10, 16, 28, 0.86);
    --panel-solid: #0a101c;
    --line: rgba(120, 160, 210, 0.16);
    --line-strong: rgba(120, 160, 210, 0.32);
    --text: #dbe6f5;
    --muted: #8295b0;
    --accent: #5cc8ff;
    --payload: #5cc8ff;
    --rocket: #ffb547;
    --debris: #c3cddb;
    --other: #a78bfa;
    --crit: #ff4d4f;
    --warn: #ff9f40;
    --watch: #ffd84d;
    --obj-a: #5cffb0;
    --obj-b: #ff6bd5;
    --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
    --sans: -apple-system, BlinkMacSystemFont, "Segoe UI", Inter, Roboto, sans-serif;
  }
  * { box-sizing: border-box; }
  [hidden] { display: none !important; }
  html, body { margin: 0; height: 100%; background: var(--bg); color: var(--text);
    font: 13px/1.45 var(--sans); overflow: hidden; }
  button, input, select { font: inherit; color: inherit; }
  b, strong { font-weight: 650; }
  .num { font-family: var(--mono); }
  .label { font: 600 10.5px var(--sans); color: var(--muted); text-transform: uppercase; letter-spacing: .07em; }
  .card { background: var(--panel); border: 1px solid var(--line); border-radius: 10px; }
  .sw { width: 9px; height: 9px; border-radius: 50%; display: inline-block; flex: none; }

  #app { position: fixed; inset: 0; display: grid;
    grid-template-columns: minmax(0, 1fr) 396px; grid-template-rows: auto minmax(0, 1fr) auto; }

  /* ---------- header ---------- */
  #top { grid-column: 1 / 3; display: flex; align-items: center; gap: 28px; padding: 10px 16px;
    background: var(--panel-solid); border-bottom: 1px solid var(--line); }
  #top h1 { margin: 0; font-size: 16px; font-weight: 650; letter-spacing: .02em; white-space: nowrap; }
  #top h1 span { color: var(--accent); }
  #top p { margin: 2px 0 0; color: var(--muted); font-size: 12px; }
  #facts { margin-left: auto; display: flex; gap: 26px; align-items: flex-start; }
  .fact b { display: block; font: 600 14px var(--mono); white-space: nowrap; }
  .fact small { color: var(--muted); font-size: 11px; white-space: nowrap; }
  .fact.key b { color: var(--watch); }

  /* ---------- stage ---------- */
  #stage { grid-column: 1; grid-row: 2; position: relative; min-width: 0; min-height: 0; overflow: hidden; }
  #stage canvas.gl { position: absolute; inset: 0; width: 100%; height: 100%; display: block; cursor: grab;
    touch-action: none; }
  #stage canvas.gl.dragging { cursor: grabbing; }
  #nogl { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center;
    text-align: center; padding: 24px; color: var(--muted); }
  #frame { position: absolute; top: 12px; left: 12px; padding: 6px 11px; font-size: 11.5px; color: var(--muted);
    white-space: nowrap; pointer-events: none; }
  #frame b { color: var(--text); font: 600 12px var(--mono); }
  #legend { position: absolute; left: 12px; bottom: 12px; padding: 8px 11px; font-size: 11.5px; color: var(--muted);
    display: flex; flex-direction: column; gap: 3px; pointer-events: none; }
  #legend .lg { display: flex; gap: 7px; align-items: center; white-space: nowrap; }
  #legend .lg i { margin: 0 2.5px; }
  #legend .lg i.sw { margin: 0 3.5px; }
  #legend .n { color: var(--text); font: 11px var(--mono); margin-left: auto; padding-left: 14px; }
  #legend hr { border: 0; border-top: 1px solid var(--line); margin: 3px 0; width: 100%; }
  .ring { width: 11px; height: 11px; border-radius: 50%; border: 2px solid; display: inline-block; flex: none;
    position: relative; }
  .ring::after { content: ""; position: absolute; left: 50%; top: 50%; width: 3px; height: 3px; margin: -1.5px;
    border-radius: 50%; background: currentColor; }
  .ring.op::before { content: ""; position: absolute; left: 50%; top: 50%; width: 14px; height: 14px;
    margin: -7px; border: 1.5px solid currentColor; transform: rotate(45deg); box-sizing: border-box; }
  #legend .lg.tall { min-height: 23px; }
  .dia { display: inline-block; width: 7px; height: 7px; border: 1.4px solid currentColor; transform: rotate(45deg);
    flex: none; box-sizing: border-box; }
  .dash { width: 16px; height: 0; border-top: 2px solid var(--watch); display: inline-block; flex: none; }
  .glow { width: 15px; height: 15px; border-radius: 50%; display: inline-block; flex: none;
    border: 1px solid rgba(255, 216, 77, 0.6);
    background: radial-gradient(circle, #fff 0, var(--watch) 28%, rgba(255, 216, 77, 0) 66%); }
  #legend .lg i.glow { margin: 0 0.5px; }
  #legend .lg i.dash { margin: 0; }
  #hint { position: absolute; right: 12px; bottom: 12px; padding: 6px 11px; font-size: 11.5px; color: var(--muted);
    pointer-events: none; text-align: right; white-space: nowrap; transition: opacity .4s; }
  #hint.used { opacity: 0; }
  #hint .short { display: none; }
  .tag { position: absolute; pointer-events: none; font: 600 11px var(--mono); padding: 2px 6px; border-radius: 5px;
    background: rgba(4, 6, 11, 0.82); border: 1px solid; white-space: nowrap; transform: translate(10px, -50%); }
  #pole { position: absolute; pointer-events: none; font: 600 11px var(--mono); color: var(--muted);
    transform: translate(-50%, -120%); }

  /* selected encounter */
  #sel { position: absolute; top: 12px; right: 12px; width: 318px; padding: 10px 12px 11px; z-index: 3;
    max-height: calc(100% - 24px); overflow-y: auto; background: rgba(10, 16, 28, 0.94); }
  #sel .head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 7px; }
  #sel .x { background: none; border: 0; padding: 0 2px; color: var(--muted); font: 17px/1 var(--sans); cursor: pointer; }
  #sel .x:hover { color: var(--text); }
  #sel .pair { display: grid; gap: 4px; margin-bottom: 9px; }
  #sel .obj { border-left: 3px solid; padding: 1px 0 1px 8px; min-width: 0; }
  #sel .obj b { display: block; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  #sel .obj small { color: var(--muted); font: 11px var(--mono); }
  #sel dl { display: grid; gap: 3px; margin: 0; }
  #sel dl > div { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; }
  #sel dt { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
  #sel dd { margin: 0; font: 600 12.5px var(--mono); text-align: right; }
  #sel dd span { display: inline-block; white-space: nowrap; }
  #sel dd span + span { margin-left: 8px; }
  #sel dd small { display: block; font: 11px var(--sans); color: var(--muted); }
  #sel .note { margin: 8px 0 0; font-size: 11.5px; color: var(--muted); }
  #sel .go { margin-top: 9px; }

  /* ---------- side panel ---------- */
  #side { grid-column: 2; grid-row: 2 / 4; display: flex; flex-direction: column; min-height: 0;
    background: var(--panel-solid); border-left: 1px solid var(--line); }
  #cards { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; padding: 12px 12px 4px; flex: none; }
  .stat { padding: 9px 11px 9px; min-width: 0; }
  .stat b { display: block; font: 600 20px/1.25 var(--mono); margin-top: 3px; white-space: nowrap; }
  .stat small { display: block; color: var(--muted); font-size: 11.5px; line-height: 1.4; margin-top: 2px; }
  .stat small span { display: block; }
  .stat small .num { color: var(--text); }
  #about { padding: 8px 0 10px 14px; color: var(--muted); font-size: 12px; line-height: 1.5;
    border-bottom: 1px solid var(--line); display: flex; flex-direction: column; flex: 0 1 auto; min-height: 0; }
  #about p { margin: 6px 0 0; text-wrap: pretty; }
  #about > p { flex: none; margin-right: 14px; }
  #about details { margin-top: 8px; flex: 0 1 auto; min-height: 0; overflow-y: auto; padding-right: 14px;
    scrollbar-color: var(--line-strong) transparent; }
  #about summary { cursor: pointer; font: 600 10.5px var(--sans); color: var(--muted); text-transform: uppercase;
    letter-spacing: .07em; position: sticky; top: 0; background: var(--panel-solid); padding-bottom: 4px; }
  #about details p:first-of-type { margin-top: 2px; }
  #about summary:hover { color: var(--text); }
  #about b { color: var(--text); font-weight: 600; }
  #about .key { color: var(--text); border-left: 3px solid var(--watch); padding-left: 9px; }
  #about .find { border-left-color: var(--accent); margin-top: 8px; }
  #about details.below { -webkit-mask-image: linear-gradient(to bottom, #000 calc(100% - 34px), transparent);
    mask-image: linear-gradient(to bottom, #000 calc(100% - 34px), transparent); }
  #about summary::after { content: ""; position: absolute; left: 0; right: 0; top: 100%; height: 14px;
    background: linear-gradient(var(--panel-solid), rgba(10, 16, 28, 0)); opacity: 0; pointer-events: none; }
  #about details.above summary::after { opacity: 1; }
  #about .alert { color: var(--text); border: 1px solid var(--warn); border-radius: 7px; padding: 6px 9px; }
  #about .alert b { color: var(--warn); }
  #listhead { padding: 10px 12px 6px; display: flex; justify-content: space-between; align-items: baseline; flex: none; }
  #listhead .n { color: var(--muted); font: 11px var(--mono); }
  #cols, .row { display: grid; grid-template-columns: 42px minmax(0, 1fr) 58px 30px; column-gap: 7px; align-items: center; }
  #cols { padding: 0 12px 5px; border-bottom: 1px solid var(--line); flex: none; }
  #cols span { font: 600 10.5px var(--sans); color: var(--muted); text-transform: uppercase; letter-spacing: .05em;
    white-space: nowrap; }
  #cols span:nth-child(n+3) { text-align: right; }
  #list { flex: 1 1 0; min-height: 128px; overflow-y: auto; scrollbar-color: var(--line-strong) transparent;
    position: relative; }
  .row { width: 100%; padding: 6px 12px; background: none; border: 0; border-bottom: 1px solid var(--line);
    text-align: left; cursor: pointer; }
  .row:hover, .row.hov { background: rgba(92, 200, 255, 0.07); }
  .row.sel { background: rgba(92, 200, 255, 0.14); box-shadow: inset 3px 0 0 var(--accent); }
  .row:focus-visible, button:focus-visible, #tl:focus-visible { outline: 2px solid var(--accent); outline-offset: -2px; }
  .row .t { font: 11.5px var(--mono); color: var(--muted); }
  .row .o { min-width: 0; }
  .row .o div { display: flex; gap: 5px; align-items: baseline; min-width: 0; }
  .row .o .ty { font: 600 10.5px var(--mono); width: 21px; flex: none; }
  .row .o .nm { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-width: 0; font-size: 12.5px; }
  .row .o .no { font: 10.5px var(--mono); color: var(--muted); flex: none; }
  .row .m { text-align: right; font: 600 12.5px var(--mono); }
  .row .m small { display: inline-flex; align-items: center; gap: 3px; font: 600 10.5px var(--sans); color: var(--text);
    border: 1px solid var(--line-strong); border-radius: 4px; padding: 0 4px 0 5px; margin-top: 2px; white-space: nowrap; }
  .row .m small .dia { width: 6px; height: 6px; border-width: 1.2px; }
  .row .v { text-align: right; font: 11.5px var(--mono); color: var(--muted); }
  #empty { padding: 16px 14px; color: var(--muted); font-size: 12px; }
  #empty button { margin-top: 8px; }

  /* ---------- transport ---------- */
  #bar { grid-column: 1; grid-row: 3; padding: 10px 16px 8px; background: var(--panel-solid);
    border-top: 1px solid var(--line); min-width: 0; }
  #ctl { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; }
  .btn { display: inline-flex; align-items: center; gap: 7px; height: 30px; padding: 0 11px; cursor: pointer;
    background: rgba(120, 160, 210, 0.08); border: 1px solid var(--line-strong); border-radius: 7px;
    font-size: 12.5px; white-space: nowrap; }
  .btn:hover { background: rgba(120, 160, 210, 0.18); }
  .btn svg { width: 12px; height: 12px; fill: currentColor; flex: none; }
  .btn.primary { background: var(--accent); border-color: var(--accent); color: #04121c; font-weight: 650;
    min-width: 92px; justify-content: center; }
  .btn.primary:hover { background: #8ad8ff; }
  .btn.icon { padding: 0 9px; }
  .btn.on { border-color: var(--accent); color: var(--accent); background: rgba(92, 200, 255, 0.12); }
  .btn[disabled] { opacity: .4; cursor: default; }
  #now { margin: 0 10px 0 6px; white-space: nowrap; }
  #now b { font: 600 15px var(--mono); }
  #now small { color: var(--muted); font: 12px var(--mono); }
  .grp { display: inline-flex; align-items: center; gap: 5px; }
  .grp .label { margin-right: 3px; }
  .grp .btn { height: 26px; padding: 0 7px; font: 12px var(--mono); }
  .sp { flex: 1; }
  #chart { margin-top: 9px; }
  #chart .head { display: flex; gap: 10px; align-items: baseline; flex-wrap: wrap; row-gap: 0; }
  #chart .head small { color: var(--muted); font-size: 11.5px; }
  #tl { display: block; width: 100%; height: 128px; margin-top: 3px; cursor: pointer; border-radius: 6px;
    touch-action: none; }
  #foot { display: flex; gap: 20px; align-items: flex-end; justify-content: space-between; margin-top: 4px; }
  #caption { margin: 0; color: var(--muted); font-size: 11.5px; line-height: 1.4; max-width: 880px; text-wrap: pretty; }
  #caption .dia { margin: 0 3px 0 4px; color: var(--watch); }
  #caption b { color: var(--text); font-weight: 600; }
  #source { color: var(--muted); font-size: 11px; white-space: nowrap; }

  /* ---------- tooltip ---------- */
  #tip { position: fixed; z-index: 20; pointer-events: none; padding: 8px 10px; font-size: 12px; display: none;
    max-width: 320px; background: #080d17; border-color: var(--line-strong); }
  #tip .label { display: block; margin-bottom: 4px; }
  #tip .o { display: flex; gap: 6px; align-items: center; white-space: nowrap; }
  #tip .o small { color: var(--muted); }
  #tip table { border-collapse: collapse; margin-top: 5px; }
  #tip td { padding: 0 12px 0 0; color: var(--muted); }
  #tip td + td { color: var(--text); font-family: var(--mono); padding: 0; text-align: right; }
  #tip .note { margin-top: 5px; color: var(--muted); font-size: 11.5px; white-space: normal; }

  @media (max-width: 1380px) {
    #app { grid-template-columns: minmax(0, 1fr) 356px; }
    #facts { gap: 18px; }
    #top p { display: none; }
    /* less room beside the globe: the hint keeps one short line, in the same corner */
    #hint .long { display: none; }
    #hint .short { display: inline; }
    #sel { padding: 9px 11px 10px; }
  }
  @media (max-height: 800px) {
    #legend { font-size: 11px; gap: 1px; padding: 6px 10px; }
    #legend .lg.tall { min-height: 21px; }
    #tl { height: 104px; }
    .stat b { font-size: 18px; }
    #cards { padding-top: 10px; }
    #bar { padding-top: 8px; }
    #chart { margin-top: 6px; }
  }

  @media (max-width: 980px) {
    html, body { overflow: auto; }
    #app { position: static; display: flex; flex-direction: column; }
    #bar { order: 2; }
    #side { order: 3; }
    #top { flex-wrap: wrap; }
    #facts { margin-left: 0; flex-wrap: wrap; }
    #stage { height: 64vh; }
    #side { border-left: 0; border-top: 1px solid var(--line); }
    #list { max-height: 60vh; flex: none; }
  }
  @media (max-width: 640px) {
    #hint { display: none; }      /* no room left beside the legend */
  }
</style>
</head>
<body>
<div id="app">
  <header id="top">
    <div>
      <h1>Orbital <span>Sentinel</span> Playback</h1>
      <p id="sub"></p>
    </div>
    <div id="facts">
      <div class="fact"><b id="f-obj"></b><small id="f-obj-s"></small></div>
      <div class="fact"><b id="f-win"></b><small id="f-win-s"></small></div>
      <div class="fact"><b id="f-step"></b><small id="f-step-s"></small></div>
      <div class="fact key"><b id="f-thr"></b><small id="f-thr-s"></small></div>
    </div>
  </header>

  <section id="stage" aria-label="3D view of the objects in orbit">
    <div id="nogl" hidden>This page needs WebGL to draw the globe. The counters, the list and the timeline below still work.</div>
    <div id="sel" class="card" hidden>
      <div class="head"><span class="label">Selected close approach</span><button class="x" id="sel-x" title="Clear the selection (Esc)" aria-label="Clear the selection">&times;</button></div>
      <div class="pair">
        <div class="obj" style="border-color:var(--obj-a)"><b id="sel-a"></b><small id="sel-a-s"></small></div>
        <div class="obj" style="border-color:var(--obj-b)"><b id="sel-b"></b><small id="sel-b-s"></small></div>
      </div>
      <dl>
        <div><dt>Miss distance</dt><dd id="sel-miss"></dd></div>
        <div><dt>Relative speed</dt><dd id="sel-rel"></dd></div>
        <div><dt>Altitude</dt><dd id="sel-alt"></dd></div>
        <div><dt>Closest approach</dt><dd><span id="sel-t"></span><span id="sel-utc"></span></dd></div>
        <div><dt>Separation now</dt><dd><span id="sel-sep"></span><small id="sel-when"></small></dd></div>
      </dl>
      <p class="note" id="sel-note"></p>
      <button class="btn go" id="sel-go">Go to the closest approach</button>
    </div>
    <div id="frame" class="card"></div>
    <div id="legend" class="card">
      <div class="lg" id="lg-pair" hidden><i class="dash" style="border-color:var(--obj-a);width:8px;margin-right:0"></i><i class="dash" style="border-color:var(--obj-b);width:8px;margin-left:0"></i><span>paths of this pair over the run</span></div>
    </div>
    <div id="hint" class="card"><span class="long">Drag to rotate &middot; scroll to zoom &middot; Space plays or pauses<br>hover a dot or a ring &middot; click a ring to select</span><span class="short">Drag to rotate &middot; scroll to zoom &middot; click a ring</span></div>
    <div id="pole" hidden>N</div>
    <div id="tag-a" class="tag" style="color:var(--obj-a)" hidden></div>
    <div id="tag-b" class="tag" style="color:var(--obj-b)" hidden></div>
  </section>

  <aside id="side">
    <div id="cards">
      <div class="card stat"><span class="label">Simulation time</span><b id="s-time"></b><small><span id="s-time-s"></span><span id="s-time-d"></span></small></div>
      <div class="card stat"><span class="label">Objects in motion</span><b id="s-obj"></b><small><span id="s-obj-s"></span><span id="s-obj-x"></span></small></div>
      <div class="card stat"><span class="label">Close approaches</span><b id="s-enc"></b><small><span id="s-enc-s"></span><span id="s-enc-o"></span></small></div>
      <div class="card stat"><span class="label" id="s-pair-l">Pairs tested this step</span><b id="s-pair"></b><small><span id="s-pair-s"></span><span id="s-pair-o"></span></small></div>
    </div>
    <div id="about"></div>
    <div id="listhead"><span class="label">Close approaches so far</span><span class="n" id="list-n"></span></div>
    <div id="cols"><span title="Minutes and seconds since the start of the run">T+ m:s</span><span>Objects</span><span>Miss km</span><span title="Relative speed at closest approach">km/s</span></div>
    <div id="list">
      <div id="empty"></div>
    </div>
  </aside>

  <footer id="bar">
    <div id="ctl">
      <button class="btn primary" id="play" title="Play or pause (Space)"></button>
      <button class="btn icon" id="prev" title="Previous close approach (Shift + Left)" aria-label="Previous close approach"><svg viewBox="0 0 12 12"><rect x="1" y="1" width="2" height="10"/><path d="M11 1v10L4 6z"/></svg></button>
      <button class="btn icon" id="next" title="Next close approach (Shift + Right)" aria-label="Next close approach"><svg viewBox="0 0 12 12"><rect x="9" y="1" width="2" height="10"/><path d="M1 1v10l7-5z"/></svg></button>
      <span id="now"><b id="now-t"></b> <small id="now-of"></small></span>
      <span class="grp" id="speeds"><span class="label">Speed</span></span>
      <span class="sp"></span>
      <button class="btn on" id="trails" aria-pressed="true" title="Show where each object has just been">Trails</button>
      <button class="btn" id="reset" title="Put the camera back where it started">Reset view</button>
    </div>
    <div id="chart">
      <div class="head"><span class="label">Close approaches over the run</span><small id="chart-sub"></small><span class="sp"></span><small id="rate"></small></div>
      <canvas id="tl" tabindex="0" role="slider" aria-label="Simulation time"></canvas>
    </div>
    <div id="foot">
      <p id="caption"></p>
      <span id="source">__SOURCE_LINE__</span>
    </div>
  </footer>
</div>
<div id="tip" class="card"></div>

<!--__THREE__-->
<script id="sim-data" type="application/json">/*__DATA__*/</script>
<script>
(function () {
  "use strict";
  const D = JSON.parse(document.getElementById("sim-data").textContent);
  const M = D.meta;
  const N = M.n_objects, F = M.n_frames, STEP = M.step_s, SPAN = (F - 1) * STEP, RE = M.earth_radius_km;
  const ENC = D.enc, E = ENC.length;
  const THR = M.threshold_km, OP = M.operational_km;

  const $ = (id) => document.getElementById(id);
  const css = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  const TYPE_COLORS = ["--payload", "--rocket", "--debris", "--other"].map(css);
  const TYPE_LABEL = ["Payload", "Rocket body", "Debris", "Other"];
  const TYPE_CODE = ["PAY", "R/B", "DEB", "OTH"];      // a text cue next to the colour
  const TYPE_PLURAL = ["payloads", "rocket bodies", "debris", "other"];
  const SEV_COLORS = ["--crit", "--warn", "--watch"].map(css);
  const SEV_LABEL = ["under 1 km", "1 to 2.5 km", "2.5 km and over"];
  const COLOR_A = css("--obj-a"), COLOR_B = css("--obj-b");
  const C_TEXT = css("--text"), C_MUTED = css("--muted"), C_ACCENT = css("--accent"), F_MONO = css("--mono");
  const sevOf = (miss) => (miss < 1 ? 0 : miss < 2.5 ? 1 : 2);
  const clamp = (v, lo, hi) => Math.min(hi, Math.max(lo, v));
  const int = (v) => Math.round(v).toLocaleString("en-US");
  const pad = (v) => String(v).padStart(2, "0");
  const km = (v) => (+v).toFixed(2);
  const speedText = (v) => (+v).toFixed(1);      // relative speed, km/s: one decimal wherever it is shown
  // Live readouts between computed frames (an object's altitude, the selected pair's separation) show
  // only the digits the positions there are good for: half a unit of the last digit has to be more than
  // the error the build measured against SGP4 (M.interp). A count below zero means tens or hundreds of km;
  // NaN means that even thousands would not be safe, and the readout is then left out. The error is
  // measured halfway through each step, where the cubic is at or within a few per cent of its worst,
  // so a tenth is added; with two or three frames there is no cubic and no such bound, hence NaN.
  const safeDigits = (err, most) => {
    let d = most;
    while (d >= -3 && 0.5 * Math.pow(10, -d) <= 1.1 * err) d--;
    return d < -3 || (F > 1 && F < 4) ? NaN : d;
  };
  // A value that rounds to nothing in tens or hundreds reads "under 100", not "about 0": it is below half
  // the unit where the page puts it, and the error is below the other half.
  const toDigits = (v, d) => {
    if (d >= 0) return d > 0 ? (+v).toFixed(d) : int(v);
    const unit = Math.pow(10, -d), r = Math.round(v / unit) * unit;
    return r > 0 ? "about " + int(r) : "under " + int(unit);
  };
  const ALT_DIGITS = safeDigits(M.interp.alt_km, 0), SEP_DIGITS = safeDigits(M.interp.sep_km, 2);
  const upTo = (km) => (km < 0.001 ? "0.001" : km < 1 ? (Math.ceil(km * 1000 - 1e-9) / 1000).toFixed(3) : (Math.ceil(km * 10 - 1e-9) / 10).toFixed(1));
  const trim = (v, digits) => String(+(+v).toFixed(digits));
  const plural = (n, one, many) => (n === 1 ? one : many);
  const clock = (s) => { s = Math.max(0, Math.floor(s + 1e-6)); return pad(Math.floor(s / 60)) + ":" + pad(s % 60); };
  // UTC stamps count whole seconds the same way as clock(), and the run starts on a whole second,
  // so "T+28:18" and its UTC time are always the same instant.
  const utc = (s) => {
    const d = new Date(M.start_ms + Math.max(0, Math.floor(s + 1e-6)) * 1000);
    return pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + ":" + pad(d.getUTCSeconds());
  };
  const utcDate = (s) => {
    const d = new Date(M.start_ms + Math.max(0, Math.floor(s + 1e-6)) * 1000);
    return d.getUTCDate() + " " + ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"][d.getUTCMonth()] + " " + d.getUTCFullYear();
  };
  const duration = (s) => {
    if (s > 0 && s < 1) return trim(s, 2) + " s";
    s = Math.max(0, Math.floor(s + 1e-6));        // whole seconds, rounded down like clock()
    const m = Math.floor(s / 60), r = s % 60;
    return m ? m + " min" + (r ? " " + r + " s" : "") : r + " s";
  };
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined) node.textContent = text;
    return node;
  };
  const setText = (id, text) => { const node = $(id); if (node.textContent !== text) node.textContent = text; };

  // Positions: [frame][object][x, y, z] in km, inertial (TEME); NaN where SGP4 failed.
  const P = (function () {
    const bin = atob(D.pos), bytes = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) bytes[i] = bin.charCodeAt(i);
    return new Float32Array(bytes.buffer);
  })();

  ENC.forEach((e, k) => { e.k = k; e.sev = sevOf(e.miss); e.op = e.miss <= OP; });
  const N_OP = ENC.filter((e) => e.op).length;
  const TOTAL_BRUTE = D.brute.reduce((a, b) => a + b, 0);
  const TOTAL_CAND = D.cand.reduce((a, b) => a + b, 0);
  const TURN_DEG = (D.gmst[F - 1] - D.gmst[0]) * 180 / Math.PI;
  // About 4 and 8 steps, taken to a round figure so the legend can state them exactly.
  const roundSpan = (s) => (s >= 60 ? Math.round(s / 10) * 10 : s >= 1 ? Math.round(s) : s);
  const LEAD = roundSpan(4 * STEP);      // a pair is linked this long before and after it passes
  const FLASH = roundSpan(8 * STEP);     // how long the flash takes to fade
  const SPEEDS = [0.1, 0.25, 0.5, 1, 2];
  const STATIC = F < 2;                  // one frame: a still picture of one instant, nothing screened

  // ------------------------------------------------------------------ //
  // State
  // ------------------------------------------------------------------ //
  let tf = 0;            // playhead, in frames (fractional while playing)
  let playing = false;
  let speed = 1;
  let selK = -1, hovK = -1, needScroll = false;
  let trailsOn = true;
  let dirty = true;
  const simT = () => tf * STEP;
  const gmstAt = (frames) => {
    const f0 = clamp(Math.floor(frames), 0, Math.max(0, F - 2)), a = frames - f0;
    return F < 2 ? D.gmst[0] : D.gmst[f0] + (D.gmst[f0 + 1] - D.gmst[f0]) * a;
  };

  // ------------------------------------------------------------------ //
  // Static text (every number comes from the run's data)
  // ------------------------------------------------------------------ //
  const stepText = trim(STEP, 1) + " s";
  const dnum = (d) => (d < 10 ? d.toFixed(1) : int(d));
  const days = (d) => dnum(d) + " days";
  // What the page may say when the list is empty. A close approach is listed when its closest point
  // is inside the run, and the screen leaves slow pairs out, so the wording says both. With one frame
  // nothing is screened; the pairs inside the radius at that instant are counted directly instead.
  const NONE_TEXT = STATIC
    ? "This build has one computed instant (--frames 1), so there is no motion to screen for close approaches. At that instant " +
      (D.cand[0] === 0 ? "no pair of objects is" : D.cand[0] === 1 ? "1 pair of objects is" : int(D.cand[0]) + " pairs of objects are") +
      " within " + trim(THR, 2) + " km of each other."
    : "The screen found no pair " + (M.min_rel_speed_km_s > 0 ? "with a relative speed of " + trim(M.min_rel_speed_km_s, 3) + " km/s or more " : "") +
      "with its closest approach within " + trim(THR, 2) + " km between T+00:00 and T+" + clock(SPAN) + ".";
  $("sub").textContent = "How close approaches (conjunctions) happen: every dot is a catalogued object on its orbit; a ring marks where two pass close to each other.";
  $("f-obj").textContent = int(N);
  $("f-obj-s").textContent = N >= M.catalog_total ? "LEO objects, the whole cached catalogue" : "of " + int(M.catalog_total) + " LEO objects in the cached catalogue";
  $("f-win").textContent = F > 1 ? duration(SPAN) : "1 instant";
  $("f-win-s").textContent = "from " + utcDate(0) + ", " + utc(0) + " UTC";
  $("f-step").textContent = F > 1 ? stepText : "1 frame";
  $("f-step-s").textContent = F > 1 ? "between computed positions" : "one computed position per object";
  $("f-thr").textContent = trim(THR, 2) + " km";
  $("f-thr-s").textContent = STATIC ? "radius counted here (operational: " + trim(OP, 2) + " km)"
    : THR === OP ? "screening radius, the operational threshold"
    : "screening radius here (operational: " + trim(OP, 2) + " km)";

  (function about() {
    const box = $("about");
    const p1 = el("p", "key");
    if (STATIC) {
      p1.textContent = NONE_TEXT;
    } else if (THR > OP) {
      p1.append("This page screens at ", el("b", null, trim(THR, 2) + " km"), ", wider than the engine's ",
        el("b", null, trim(OP, 2) + " km operational threshold"),
        E ? ", so that a run this short has close approaches to show. " : ". " + NONE_TEXT);
      if (E) p1.append(el("b", null, int(N_OP) + " of the " + int(E)), " here " + plural(N_OP, "is", "are") + " within\u00a0" + trim(OP, 2) + "\u00a0km.");
    } else if (THR === OP) {
      p1.append("This build screens at the engine's ", el("b", null, trim(OP, 2) + " km operational threshold"), ".");
    } else {
      p1.append("This build screens at ", el("b", null, trim(THR, 2) + " km"), ", tighter than the engine's " +
        trim(OP, 2) + " km operational threshold.");
    }
    box.append(p1);

    // Shown only when --start puts the run far from the epochs of the element sets.
    const age = M.epoch_age_days;
    if (age && Math.abs(age.median) > M.max_epoch_age_days) {
      const warn = el("p", "alert");
      warn.append(el("b", null, "\u26a0 Warning: "), "this run starts " + days(Math.abs(age.median)) + (age.median > 0 ? " after" : " before") +
        " the median epoch of the element sets, beyond the " + trim(M.max_epoch_age_days, 1) +
        "-day limit the catalogue filter uses. SGP4 positions that far from the epoch are not reliable, so treat this run as an illustration only.");
      box.append(warn);
    }

    // Where the close approaches happen. Said only when the data shows a clear concentration, and
    // crowding is named as a likely cause only when the crowding estimate is close to what the run shows
    // (see polar_statistics in simulate.py for the estimate).
    const polar = M.polar;
    const polarShown = !!polar && E >= 20 && polar.enc_share >= 2 * polar.area_share;
    const denser = polarShown && polar.time_share > polar.area_share;
    const crowding = denser && Math.abs(polar.crowding_share - polar.enc_share) <= 0.25 * polar.enc_share;
    const pct = (share) => Math.round(share * 100) + "%";
    if (polarShown) {
      const find = el("p", "key find");
      find.append(el("b", null, int(polar.enc_count) + " of the " + int(E)), " close approaches are above " + polar.lat_deg +
        "\u00b0 latitude, north or south, a band with " + pct(polar.area_share) + " of the globe's surface." +
        (crowding ? " A likely cause is crowding: the objects spend " + pct(polar.time_share) + " of their time there." : ""));
      box.append(find);
    }

    const more = el("details");
    more.id = "more";
    more.append(el("summary", null, "How this run was built"));
    box.append(more);

    const p2 = el("p");
    const pool = int(M.catalog_total) + " LEO objects in the cached catalogue (perigee below " + int(M.leo_ceiling_km) + "\u00a0km, element sets no more than " + trim(M.max_epoch_age_days, 1) + " days old when the page was built" + (M.exclude_deep_space ? ", period under 225\u00a0min" : "") + ")";
    let who = M.sample === "spread"
      ? "The " + int(N) + " objects are spread evenly through the " + pool
      : N >= M.catalog_total
        ? "The page shows all " + pool
        : "The " + int(N) + " objects are the first in catalogue order (NORAD " + M.norad_min + " to " + M.norad_max + ") of the " + pool;
    if (M.launch_year_min) who += M.launch_year_min === M.launch_year_max ? ", all from launches in " + M.launch_year_min : ", from launches between " + M.launch_year_min + " and " + M.launch_year_max;
    who += M.starlink ? "; " + int(M.starlink) + " are Starlink satellites." : "; none is a Starlink satellite.";
    if (M.median_period_min) {
      const share = SPAN / 60 / M.median_period_min;
      who += " Their median orbital period is " + Math.round(M.median_period_min) + " min" +
        (share >= 0.095 ? ", so the run lasts " + share.toFixed(1) + " of a typical orbit." : ".");
    }
    if (age) {
      who += age.min >= 0 ? " At the start of the run the element sets are between " + dnum(age.min) + " and " + days(age.max) + " old (median " + days(age.median) + ")."
        : age.max <= 0 ? " The run starts between " + dnum(-age.max) + " and " + days(-age.min) + " before the epochs of the element sets (median " + days(-age.median) + ")."
        : " The run starts between " + days(-age.min) + " before and " + days(age.max) + " after the epochs of the element sets (median " + days(Math.abs(age.median)) + (age.median >= 0 ? " after" : " before") + ").";
    }
    p2.textContent = who;
    more.append(p2);

    const p3 = el("p");
    // What a dot does between frames, with the error the build measured halfway through every step.
    const IP = M.interp, rough = !(ALT_DIGITS >= 0) || (E > 0 && !(SEP_DIGITS >= 2));
    const leftOut = ALT_DIGITS !== ALT_DIGITS || (E > 0 && SEP_DIGITS !== SEP_DIGITS);
    const between = !IP.samples ? "" : (IP.straight < IP.samples
        ? "Between them each dot follows the curve through its four nearest computed positions" +
          (IP.straight ? " (a straight line at interpolated height where there are not four)" : "")
        : "Between them each dot moves along a straight line, kept at the height interpolated between the two frames") +
      ". Checked at build time halfway between frames, every object is within " + upTo(IP.pos_km) + "\u00a0km of its SGP4 position" +
      (rough ? ", so the live altitude and separation readouts are rounded to match" + (leftOut ? " or left out" : "") + ". " : ". ") +
      (E > 0 && !(SEP_DIGITS >= 2) && IP.line_s > 0 ? "Within " + IP.line_s + "\u00a0s of a close approach" + (M.unresolved ? " that has SGP4 values" : "") + " the separation is worked out from its miss distance and relative speed instead; there the build found that within " + IP.line_km + "\u00a0km of SGP4 for every one. " : "");
    let how = F > 1 ? "Positions come from SGP4 every " + stepText + ". " + between +
      "The view is inertial, so the Earth turns under the orbits: " + trim(TURN_DEG, 1) + "\u00b0 in this run."
      : "Positions come from SGP4 at one instant, so nothing moves on this page. The view is inertial.";
    if (E) {
      const solved = E - M.unresolved;
      how += " The engine's screen finds each close approach by assuming straight-line motion within a step.";
      if (solved > 0) {
        how += " The time, miss distance, relative speed, altitude and position shown " +
          (M.unresolved ? "for " + int(solved) + " of the " + int(E) + " " : E === 1 ? "for it " : "for each one ") +
          "are then computed with SGP4 itself at the closest approach, as the main pipeline does for its closest encounters. The screen's own miss " +
          plural(solved, "distance was", "distances were") + " within " +
          (M.worst_check_km < 0.001 ? "0.001" : (Math.ceil(M.worst_check_km * 1000 - 1e-9) / 1000).toFixed(3)) + "\u00a0km of " + plural(solved, "that", "those") + ".";
      }
      if (M.unresolved) how += " SGP4 could not place " + int(M.unresolved) + " of them at the closest approach, so " + plural(M.unresolved, "that one shows", "those show") + " the screen's estimate.";
    }
    p3.textContent = how;
    more.append(p3);

    // How the count on the page is reached, and what the co-orbiting filter left out.
    const p3b = el("p");
    let counted = "";
    if (M.raw_detections > 0) {
      const aside = [];
      if (M.passes_outside) aside.push(int(M.passes_outside) + " " + plural(M.passes_outside, "has its", "have their") + " closest point outside the run");
      if (M.passes_over) aside.push("SGP4 puts " + int(M.passes_over) + " beyond " + trim(THR, 2) + "\u00a0km");
      if (M.passes_slow) aside.push("SGP4 puts " + int(M.passes_slow) + " below " + trim(M.min_rel_speed_km_s, 3) + "\u00a0km/s");
      counted = "The screen flagged a pair in " + int(M.raw_detections) + " step " + plural(M.raw_detections, "test", "tests") +
        ". Consecutive steps for the same pair count once" +
        (M.passes_same ? ", as " + plural(M.passes_same, "does", "do") + " " + int(M.passes_same) + " that SGP4 traces to a pass already counted" : "") + ", which gives " +
        (aside.length ? int(M.passes) + " " + plural(M.passes, "pass", "passes") + ". Of those, " +
            (aside.length > 1 ? aside.slice(0, -1).join(", ") + " and " + aside[aside.length - 1] : aside[0]) + ", which leaves " +
            (E ? "the " + int(E) + " " + plural(E, "close approach", "close approaches") + " shown. " : "none to show. ")
          : "the " + int(E) + " " + plural(E, "close approach", "close approaches") + " shown. ");
    }
    if (M.min_rel_speed_km_s > 0 && !STATIC) {
      counted += "As in the main pipeline, pairs moving slower than " + trim(M.min_rel_speed_km_s, 3) + "\u00a0km/s relative to each other are left out as co\u2011orbiting; " +
        (M.slow_pairs ? "that removed " + int(M.slow_pairs) + " " + plural(M.slow_pairs, "pair", "pairs") + " found within " + trim(THR, 2) + "\u00a0km in this run."
          : "no pair within " + trim(THR, 2) + "\u00a0km was removed that way in this run.");
    }
    if (counted) { p3b.textContent = counted; more.append(p3b); }

    const p4 = el("p");
    p4.textContent = STATIC ? "Comparing every object with every other at this instant would take " + int(TOTAL_BRUTE) + " pair tests. A KD\u2011tree query returns the " +
      plural(TOTAL_CAND, "pair", "pairs") + " within " + trim(THR, 2) + "\u00a0km (" + int(TOTAL_CAND) + " here) without them."
      : "Over the run, brute force would test " + int(TOTAL_BRUTE) + " pairs. The KD\u2011tree sent " + int(TOTAL_CAND) +
      " of them on to the exact test" + (TOTAL_CAND ? " (1 in " + int(TOTAL_BRUTE / TOTAL_CAND) + ")" : "") + ": the pairs closer than " + int(M.screening_radius_km) + "\u00a0km, which is the " +
      trim(THR, 2) + "\u00a0km radius plus the distance covered in half a step at " + trim(M.max_rel_speed_km_s, 1) + "\u00a0km/s, the fastest closing speed the engine assumes.";
    more.append(p4);

    // The numbers behind the sentence on latitude above the notes.
    if (polarShown) {
      const p5 = el("p");
      p5.textContent = "Above " + polar.lat_deg + "\u00b0 latitude: " + int(polar.objects_reaching) + " of the " + int(N) + " objects reach it, and together the objects spend " +
        pct(polar.time_share) + " of their time over that " + pct(polar.area_share) + " of the surface" +
        (denser ? ". If the number of close approaches in a region grows with the square of how densely objects fill it, and the band and the rest of the globe are each taken as evenly filled, " +
            pct(polar.crowding_share) + " of them would be above " + polar.lat_deg + "\u00b0; this run has " + pct(polar.enc_share) + "."
          : ", so the band is no more crowded than the rest of the globe.");
      more.append(p5);
    }
  })();

  (function legend() {
    const box = $("legend"), pair = $("lg-pair");
    const row = (icon, text, count) => {
      const line = el("div", "lg");
      line.append(icon, el("span", null, text));
      if (count !== undefined) line.append(el("b", "n", count));
      box.insertBefore(line, pair);
      return line;
    };
    M.type_counts.forEach((count, code) => {
      if (!count) return;
      const sw = el("i", "sw"); sw.style.background = TYPE_COLORS[code];
      row(sw, TYPE_LABEL[code], int(count));
    });
    if (!E) return;
    box.insertBefore(el("hr"), pair);
    [0, 1, 2].filter((sev) => ENC.some((e) => e.sev === sev)).forEach((sev) => {
      const ring = el("i", "ring"); ring.style.color = SEV_COLORS[sev];
      row(ring, "close approach, miss " + SEV_LABEL[sev]);
    });
    if (THR > OP && N_OP) {
      const ring = el("i", "ring op");
      ring.style.color = SEV_COLORS[Math.max.apply(null, ENC.filter((e) => e.op).map((e) => e.sev))];
      row(ring, "diamond: within " + trim(OP, 2) + " km (operational)").classList.add("tall");
    }
    row(el("i", "glow"), "glow, wide circle: passed in the last " + duration(FLASH));
    row(el("i", "dash"), "line: pair within " + duration(LEAD) + " of passing");
  })();

  $("chart-sub").textContent = "miss distance against time since the start";
  $("tl").title = "Drag or click to move through the run; click a dot to select that close approach";
  (function caption() {
    const c = $("caption");
    if (!E) {
      c.textContent = NONE_TEXT;
    } else if (THR > OP) {
      c.append("Each dot is one close approach; filled dots have happened, hollow ones are still to come. ",
        el("b", null, int(N_OP) + " of " + int(E)), " " + plural(N_OP, "is", "are") + " within the " + trim(OP, 2) +
        " km operational threshold (the band under the dashed line)");
      if (N_OP) c.append(" and " + plural(N_OP, "is", "are") + " outlined with a diamond", el("i", "dia"));
      c.append(E - N_OP ? "; the other " + int(E - N_OP) + " " + plural(E - N_OP, "appears", "appear") + " only because this page screens at " + trim(THR, 2) + " km." : ".");
    } else {
      c.append("Each dot is one close approach; filled dots have happened, hollow ones are still to come. ",
        el("b", null, int(E)), " " + plural(E, "has its", "have their") + " closest point within " + trim(THR, 2) + " km and inside the run.");
    }
  })();

  // ------------------------------------------------------------------ //
  // Close-approach list (newest first; rows appear as the playhead passes them)
  // ------------------------------------------------------------------ //
  const rows = [];
  (function buildList() {
    const list = $("list");
    for (let k = E - 1; k >= 0; k--) {
      const e = ENC[k];
      const row = el("button", "row");
      row.type = "button";
      row.hidden = true;
      row.append(el("span", "t", clock(e.t)));
      const names = el("span", "o");
      const twins = D.names[e.i] === D.names[e.j];     // same name twice: tell them apart by NORAD number
      [e.i, e.j].forEach((idx) => {
        const line = el("div");
        const code = el("span", "ty", TYPE_CODE[D.types[idx]]); code.style.color = TYPE_COLORS[D.types[idx]];
        line.title = D.names[idx] + " (" + TYPE_LABEL[D.types[idx]].toLowerCase() + ", NORAD " + D.norad[idx] + ")";
        line.append(code, el("span", "nm", D.names[idx]));
        if (twins) line.append(el("span", "no", "#" + D.norad[idx]));
        names.append(line);
      });
      row.append(names);
      const miss = el("span", "m");
      const value = el("div", null, km(e.miss));
      value.style.color = SEV_COLORS[e.sev];
      miss.append(value);
      if (e.op && THR > OP) {
        const badge = el("small");
        badge.title = "Within the " + trim(OP, 2) + " km operational threshold";
        badge.append(el("i", "dia"), "≤ " + trim(OP, 2) + " km");
        miss.append(badge);
      }
      row.append(miss, el("span", "v", speedText(e.rel)));
      row.addEventListener("click", () => { select(k); goTo(e.t); });
      row.addEventListener("mouseenter", () => setHover(k));
      row.addEventListener("mouseleave", () => setHover(-1));
      list.append(row);
      rows[k] = row;
    }
    const empty = $("empty");
    if (!E) {
      empty.textContent = NONE_TEXT;
    } else {
      empty.append("No close approach yet. " + (ENC[0].t < 1 ? "The first comes within the first second." : "The first is at T+" + clock(ENC[0].t) + "."), el("br"));
      const jump = el("button", "btn", "Go to the first one");
      jump.addEventListener("click", () => { select(0); goTo(ENC[0].t); });
      empty.append(jump);
    }
  })();
  // The notes open by default only where they fit whole and the list below keeps room for several
  // rows (or where the panels are stacked and the page scrolls). When they are opened in less room they
  // scroll inside their own box, and a fade at the cut edge shows that there is more.
  (function fitNotes() {
    const more = $("more"), list = $("list");
    let touched = false;
    more.querySelector("summary").addEventListener("click", () => { touched = true; });
    const cue = () => {
      more.classList.toggle("above", more.open && more.scrollTop > 2);
      more.classList.toggle("below", more.open && more.scrollTop + more.clientHeight < more.scrollHeight - 2);
    };
    const fit = () => {
      if (!touched) {
        more.open = true;
        const stacked = getComputedStyle($("app")).position === "static";
        if (!stacked && (list.clientHeight < 200 || more.scrollHeight > more.clientHeight + 2)) more.open = false;
      }
      cue();
    };
    more.addEventListener("scroll", cue, { passive: true });
    more.addEventListener("toggle", cue);
    fit();
    window.addEventListener("resize", fit);
  })();
  let shown = 0;   // encounters 0 .. shown-1 have happened
  function countSoFar(t) {
    let lo = 0, hi = E;
    while (lo < hi) { const mid = (lo + hi) >> 1; if (ENC[mid].t <= t + 1e-6) lo = mid + 1; else hi = mid; }
    return lo;
  }

  // ------------------------------------------------------------------ //
  // 3D scene
  // ------------------------------------------------------------------ //
  const stage = $("stage");
  let renderer = null;
  try {
    if (typeof THREE === "undefined") throw new Error("three.js did not load");
    renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
  } catch (err) {
    if (typeof THREE === "undefined") $("nogl").textContent = "The 3D library did not load (a page built with --cdn needs an internet connection), so the globe cannot be drawn. The counters, the list and the timeline below still work.";
    $("nogl").hidden = false;
    ["frame", "legend", "hint"].forEach((id) => { $(id).hidden = true; });
  }
  const G = renderer ? buildScene() : null;

  function buildScene() {
    const PX = Math.min(window.devicePixelRatio || 1, 2);
    renderer.setPixelRatio(PX);
    renderer.setClearColor(new THREE.Color(css("--bg")));
    renderer.domElement.className = "gl";
    stage.prepend(renderer.domElement);

    const scene = new THREE.Scene();
    const camera = new THREE.PerspectiveCamera(34, 1, 200, 900000);
    const eci = new THREE.Group();          // children use inertial km, z = north
    eci.rotation.x = -Math.PI / 2;
    scene.add(eci);

    // Background stars (fixed seed, so two screenshots match)
    {
      let seed = 20261211;
      const rnd = () => ((seed = (seed * 1664525 + 1013904223) >>> 0) / 4294967296);
      const n = 1800, arr = new Float32Array(n * 3);
      for (let i = 0; i < n; i++) {
        const u = rnd() * 2 - 1, th = rnd() * Math.PI * 2, r = 600000, s = Math.sqrt(1 - u * u);
        arr.set([r * s * Math.cos(th), r * u, r * s * Math.sin(th)], i * 3);
      }
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(arr, 3));
      const stars = new THREE.Points(g, new THREE.PointsMaterial({ color: 0x4a5a72, size: 1.2, sizeAttenuation: false }));
      stars.frustumCulled = false;
      scene.add(stars);
    }

    // Earth: texture drawn from the coastline rings, turned by GMST each frame
    function earthTexture() {
      const W = 4096, H = 2048;
      const c = document.createElement("canvas");
      c.width = W; c.height = H;
      const g = c.getContext("2d");
      g.fillStyle = "#0a1a2e";
      g.fillRect(0, 0, W, H);
      const X = (lon) => ((lon + 180) / 360) * W;
      const Y = (lat) => ((90 - lat) / 180) * H;
      g.strokeStyle = "rgba(110,170,230,0.10)";
      g.lineWidth = 1.5;
      for (let lon = -180; lon <= 180; lon += 15) { g.beginPath(); g.moveTo(X(lon), 0); g.lineTo(X(lon), H); g.stroke(); }
      for (let lat = -75; lat <= 75; lat += 15) { g.beginPath(); g.moveTo(0, Y(lat)); g.lineTo(W, Y(lat)); g.stroke(); }
      if (D.land && D.land.length) {
        // The outlines are stored with longitudes wrapped to +-180, so a coast that crosses the
        // antimeridian jumps from one edge of the map to the other. Unwrap each ring, then draw it
        // three times (shifted by -360, 0 and +360 degrees) so both sides of the seam are filled.
        const rings = D.land.map((ring) => {
          const pts = [[ring[0][0], ring[0][1]]];
          for (let k = 1; k < ring.length; k++) {
            let lon = ring[k][0];
            const prev = pts[k - 1][0];
            while (lon - prev > 180) lon -= 360;
            while (lon - prev < -180) lon += 360;
            pts.push([lon, ring[k][1]]);
          }
          // an ordinary ring comes back to its first longitude; one that circles a pole ends 360 away
          const polar = Math.abs(pts[pts.length - 1][0] - pts[0][0]) > 180;
          const pole = polar ? (pts.reduce((a, p) => a + p[1], 0) < 0 ? -90 : 90) : 0;
          return { pts, polar, pole };
        });
        const trace = (closeOverPole) => {
          g.beginPath();
          for (const ring of rings) {
            for (const shift of [-360, 0, 360]) {
              ring.pts.forEach((pt, k) => (k ? g.lineTo(X(pt[0] + shift), Y(pt[1])) : g.moveTo(X(pt[0] + shift), Y(pt[1]))));
              if (!ring.polar) g.closePath();
              else if (closeOverPole) {
                g.lineTo(X(ring.pts[ring.pts.length - 1][0] + shift), Y(ring.pole));
                g.lineTo(X(ring.pts[0][0] + shift), Y(ring.pole));
                g.closePath();
              }
            }
          }
        };
        trace(true);
        g.fillStyle = "#1c3450";
        g.fill("evenodd");
        trace(false);
        g.strokeStyle = "rgba(140,200,255,0.55)";
        g.lineWidth = 2.2;
        g.stroke();
      }
      g.strokeStyle = "rgba(255,216,77,0.38)";   // equator
      g.lineWidth = 2.5;
      g.beginPath(); g.moveTo(0, Y(0)); g.lineTo(W, Y(0)); g.stroke();
      const tex = new THREE.CanvasTexture(c);
      tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
      return tex;
    }
    const earthGeo = new THREE.SphereGeometry(RE, 128, 64);
    earthGeo.rotateX(Math.PI / 2);          // pole on local +z, longitude 0 on +x
    const earth = new THREE.Mesh(earthGeo, new THREE.ShaderMaterial({
      uniforms: { map: { value: earthTexture() } },
      vertexShader: `
        varying vec2 vUv; varying vec3 vN; varying vec3 vV;
        void main() {
          vUv = uv;
          vec4 mv = modelViewMatrix * vec4(position, 1.0);
          vN = normalize(normalMatrix * normal);
          vV = normalize(-mv.xyz);
          gl_Position = projectionMatrix * mv;
        }`,
      fragmentShader: `
        uniform sampler2D map;
        varying vec2 vUv; varying vec3 vN; varying vec3 vV;
        void main() {
          float facing = clamp(dot(normalize(vN), normalize(vV)), 0.0, 1.0);
          vec3 c = texture2D(map, vUv).rgb;
          gl_FragColor = vec4(c * (0.62 + 0.78 * pow(facing, 0.7)), 1.0);
        }`,
    }));
    eci.add(earth);

    eci.add(new THREE.Mesh(
      new THREE.SphereGeometry(RE * 1.03, 96, 48),
      new THREE.ShaderMaterial({
        transparent: true, depthWrite: false, blending: THREE.AdditiveBlending, side: THREE.BackSide,
        vertexShader: `
          varying vec3 vN; varying vec3 vP;
          void main() {
            vN = normalize(normalMatrix * normal);
            vec4 mv = modelViewMatrix * vec4(position, 1.0);
            vP = mv.xyz;
            gl_Position = projectionMatrix * mv;
          }`,
        fragmentShader: `
          varying vec3 vN; varying vec3 vP;
          void main() {
            float f = pow(clamp(1.0 + dot(normalize(vN), normalize(-vP)), 0.0, 1.0), 4.0);
            gl_FragColor = vec4(0.30, 0.62, 1.0, 1.0) * f * 0.9;
          }`,
      })
    ));

    // Rotation axis through the poles, labelled N on screen
    const POLE_LEN = RE * 1.22;
    {
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(new Float32Array([0, 0, -POLE_LEN, 0, 0, POLE_LEN]), 3));
      const axis = new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0xdbe6f5, transparent: true, opacity: 0.35 }));
      axis.frustumCulled = false;
      eci.add(axis);
    }

    // ---- objects ----
    const cur = new Float32Array(N * 3);            // inertial positions at the playhead
    const typeRGB = TYPE_COLORS.map((c) => new THREE.Color(c));
    const objGeo = new THREE.BufferGeometry();
    const objPos = new THREE.BufferAttribute(cur, 3);
    objPos.setUsage(THREE.DynamicDrawUsage);
    const tint = new Float32Array(N * 3);
    for (let i = 0; i < N; i++) typeRGB[D.types[i]].toArray(tint, i * 3);
    const hl = new Float32Array(N);
    const hlAttr = new THREE.BufferAttribute(hl, 1);
    hlAttr.setUsage(THREE.DynamicDrawUsage);
    objGeo.setAttribute("position", objPos);
    objGeo.setAttribute("tint", new THREE.BufferAttribute(tint, 3));
    objGeo.setAttribute("hl", hlAttr);
    const objects = new THREE.Points(objGeo, new THREE.ShaderMaterial({
      transparent: true, depthWrite: false,
      uniforms: { size: { value: 3.4 * PX } },
      vertexShader: `
        attribute vec3 tint; attribute float hl;
        uniform float size;
        varying vec3 vC; varying float vHl;
        void main() {
          vC = tint; vHl = hl;
          vec4 mv = modelViewMatrix * vec4(position, 1.0);
          gl_Position = projectionMatrix * mv;
          gl_PointSize = size * (1.0 + 1.5 * hl);
        }`,
      fragmentShader: `
        varying vec3 vC; varying float vHl;
        void main() {
          float r = length(gl_PointCoord - 0.5);
          if (r > 0.5) discard;
          float a = smoothstep(0.5, 0.32, r);
          gl_FragColor = vec4(mix(vC, vec3(1.0), 0.55 * vHl), a);
        }`,
    }));
    objects.frustumCulled = false;
    objects.renderOrder = 2;
    eci.add(objects);

    // ---- trails: where each object was over the last TRAIL steps ----
    const TRAIL = 3;
    const trPos = new Float32Array(N * TRAIL * 6);
    const trCol = new Float32Array(N * TRAIL * 6);
    for (let i = 0; i < N; i++) {
      const c = typeRGB[D.types[i]];
      for (let m = 0; m < TRAIL; m++) {
        const o = (i * TRAIL + m) * 6, b0 = 0.36 * (1 - m / TRAIL), b1 = 0.36 * (1 - (m + 1) / TRAIL);
        trCol[o] = c.r * b0; trCol[o + 1] = c.g * b0; trCol[o + 2] = c.b * b0;
        trCol[o + 3] = c.r * b1; trCol[o + 4] = c.g * b1; trCol[o + 5] = c.b * b1;
      }
    }
    const trGeo = new THREE.BufferGeometry();
    const trAttr = new THREE.BufferAttribute(trPos, 3);
    trAttr.setUsage(THREE.DynamicDrawUsage);
    trGeo.setAttribute("position", trAttr);
    trGeo.setAttribute("color", new THREE.BufferAttribute(trCol, 3));
    const trails = new THREE.LineSegments(trGeo, new THREE.LineBasicMaterial({
      vertexColors: true, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
    trails.frustumCulled = false;
    trails.renderOrder = 1;
    eci.add(trails);

    // ---- close approaches: a ring where each happened, a flash when it happens ----
    const encPos = new Float32Array(Math.max(1, E) * 3);
    const encTint = new Float32Array(Math.max(1, E) * 3);
    const encState = new Float32Array(Math.max(1, E) * 3);   // visibility, flash, emphasis
    const encOp = new Float32Array(Math.max(1, E));          // 1 = inside the operational threshold
    const sevRGB = SEV_COLORS.map((c) => new THREE.Color(c));
    ENC.forEach((e, k) => { encPos.set(e.p, k * 3); sevRGB[e.sev].toArray(encTint, k * 3); encOp[k] = e.op && THR > OP ? 1 : 0; });
    const encGeo = new THREE.BufferGeometry();
    const encStateAttr = new THREE.BufferAttribute(encState, 3);
    encStateAttr.setUsage(THREE.DynamicDrawUsage);
    encGeo.setAttribute("position", new THREE.BufferAttribute(encPos, 3));
    encGeo.setAttribute("tint", new THREE.BufferAttribute(encTint, 3));
    encGeo.setAttribute("state", encStateAttr);
    encGeo.setAttribute("op", new THREE.BufferAttribute(encOp, 1));
    encGeo.setDrawRange(0, E);
    // A marker is a flat sprite, so the depth buffer would cut one whose centre is just behind the
    // limb into an arc. Instead each marker is tested as a whole: the sight line from the camera to
    // its centre either passes through the Earth (not drawn) or does not (drawn complete). This is
    // the same test project() uses for picking, so what can be clicked is what can be seen.
    const markers = new THREE.Points(encGeo, new THREE.ShaderMaterial({
      transparent: true, depthWrite: false, depthTest: false,
      uniforms: { px: { value: PX }, re: { value: RE } },
      vertexShader: `
        attribute vec3 tint; attribute vec3 state; attribute float op;
        uniform float px; uniform float re;
        varying vec3 vTint; varying vec3 vState; varying float vSize; varying float vOp;
        void main() {
          vTint = tint; vState = state; vOp = op;
          vec4 mv = modelViewMatrix * vec4(position, 1.0);
          gl_Position = projectionMatrix * mv;
          vec3 eye = cameraPosition / re;                               // in Earth radii
          vec3 ray = (modelMatrix * vec4(position, 1.0)).xyz / re - eye;
          float a = dot(ray, ray), b = 2.0 * dot(eye, ray), c = dot(eye, eye) - 1.0;
          float disc = b * b - 4.0 * a * c;
          float s = disc > 0.0 ? (-b - sqrt(disc)) / (2.0 * a) : -1.0;  // where the sight line meets the Earth
          bool behind = s > 0.0 && s < 1.0;
          vSize = (state.x <= 0.0 || behind) ? 0.0 : (state.y > 0.0 ? 104.0 : 42.0);
          gl_PointSize = vSize * px;
          if (vSize <= 0.0) gl_Position = vec4(2.0, 2.0, 2.0, 1.0);    // outside the view
        }`,
      fragmentShader: `
        varying vec3 vTint; varying vec3 vState; varying float vSize; varying float vOp;
        void main() {
          if (vSize <= 0.0) discard;
          vec2 q = (gl_PointCoord - 0.5) * vSize;                 // CSS px from the centre
          float r = length(q);
          float p = vState.y;
          // the marker: a ring with a dot, and a diamond round it when inside the operational threshold
          float diamond = vOp * smoothstep(1.25, 0.35, abs(abs(q.x) + abs(q.y) - 15.5) * 0.7071);
          float ring = max(smoothstep(1.5, 0.4, abs(r - 6.5)), diamond);
          float core = smoothstep(2.6, 1.5, r);
          // the flash: a soft glow and one thin wave that starts outside the marker and runs outwards
          float glow = p * p * exp(-r * r / (2.0 * 13.0 * 13.0));
          float wave = 0.55 * p * smoothstep(1.5, 0.3, abs(r - (24.0 + 26.0 * (1.0 - p))));
          float em = vState.z * smoothstep(1.4, 0.4, abs(r - 19.0));
          vec3 col = mix(vTint, vec3(1.0), clamp(0.55 * glow + em + 0.35 * core * p, 0.0, 1.0));
          float alpha = clamp(max(ring, core) * vState.x + 0.85 * glow + wave + em, 0.0, 1.0);
          if (alpha < 0.01) discard;
          gl_FragColor = vec4(col, alpha);
        }`,
    }));
    markers.frustumCulled = false;
    markers.renderOrder = 4;
    eci.add(markers);

    // ---- link between two objects that are about to pass, or have just passed ----
    const MAX_LINKS = Math.max(1, E);
    const lkPos = new Float32Array(MAX_LINKS * 6), lkCol = new Float32Array(MAX_LINKS * 6);
    const lkGeo = new THREE.BufferGeometry();
    const lkPosAttr = new THREE.BufferAttribute(lkPos, 3), lkColAttr = new THREE.BufferAttribute(lkCol, 3);
    lkPosAttr.setUsage(THREE.DynamicDrawUsage); lkColAttr.setUsage(THREE.DynamicDrawUsage);
    lkGeo.setAttribute("position", lkPosAttr);
    lkGeo.setAttribute("color", lkColAttr);
    const links = new THREE.LineSegments(lkGeo, new THREE.LineBasicMaterial({
      vertexColors: true, transparent: true, blending: THREE.AdditiveBlending, depthWrite: false }));
    links.frustumCulled = false;
    links.renderOrder = 3;
    eci.add(links);

    // ---- orbit tracks of the selected (or hovered) pair over the whole run ----
    const trackMat = [COLOR_A, COLOR_B].map((c) => new THREE.LineBasicMaterial({ color: new THREE.Color(c), transparent: true, opacity: 0.85, depthWrite: false }));
    const tracks = [0, 1].map((s) => {
      const g = new THREE.BufferGeometry();
      g.setAttribute("position", new THREE.BufferAttribute(new Float32Array(F * 3), 3));
      const line = new THREE.Line(g, trackMat[s]);
      line.frustumCulled = false; line.visible = false; line.renderOrder = 3;
      eci.add(line);
      return line;
    });
    let trackK = -1;
    function setTracks(k) {
      if (k === trackK) return;
      trackK = k;
      tracks.forEach((line, s) => {
        line.visible = k >= 0;
        if (k < 0) return;
        const idx = s ? ENC[k].j : ENC[k].i, arr = line.geometry.attributes.position.array;
        let n = 0;
        for (let f = 0; f < F; f++) {
          const o = (f * N + idx) * 3;
          if (P[o] !== P[o]) continue;
          arr[n * 3] = P[o]; arr[n * 3 + 1] = P[o + 1]; arr[n * 3 + 2] = P[o + 2]; n++;
        }
        line.geometry.setDrawRange(0, n);
        line.geometry.attributes.position.needsUpdate = true;
      });
    }

    // ---- camera: orbit about the Earth's centre ----
    const cam = { az: 0, el: 0, dist: 1 };
    let userZoom = false;
    const home = { az: D.gmst[0] + 15 * Math.PI / 180, el: 22 * Math.PI / 180 };
    let width = 1, height = 1;
    function fitDistance() {
      // Largest circle around the stage centre that holds the globe and the shell of orbits up to
      // 1,900 km, and stays clear of the legend, the frame note and the hint.
      const cx = width / 2, cy = height / 2, box = stage.getBoundingClientRect();
      let r = 0.96 * Math.min(cx, cy);
      [["legend", $("lg-pair").hidden ? 22 : 0], ["frame", 0], ["hint", 0]].forEach(([id, grow]) => {
        const node = $(id);
        if (!node.offsetWidth) return;
        const b = node.getBoundingClientRect();
        const dx = Math.max(b.left - box.left - cx, cx - (b.right - box.left), 0);
        const dy = Math.max(b.top - grow - box.top - cy, cy - (b.bottom - box.top), 0);
        r = Math.min(r, Math.hypot(dx, dy) - 8);
      });
      r = Math.max(r, 0.5 * Math.min(cx, cy));
      // the card for a selected pair takes the room to the right of that circle, within sensible limits
      $("sel").style.width = Math.round(clamp(cx - r - 20, 236, 318)) + "px";
      const theta = Math.atan(r * Math.tan((camera.fov * Math.PI / 180) / 2) / cy);
      return (RE + 1900) / Math.sin(theta);
    }
    function applyCam() {
      const ce = Math.cos(cam.el);
      camera.position.set(cam.dist * ce * Math.cos(cam.az), cam.dist * Math.sin(cam.el), -cam.dist * ce * Math.sin(cam.az));
      camera.up.set(0, 1, 0);
      camera.lookAt(0, 0, 0);
      camera.updateMatrixWorld();
    }
    function resetCam() { camTarget = null; cam.az = home.az; cam.el = home.el; userZoom = false; cam.dist = fitDistance(); applyCam(); dirty = true; }
    // Turn the camera towards a close approach that is behind the Earth or off the edge of the view.
    let camTarget = null;
    function covered(at) {              // is this stage point under the selection card or the legend?
      const box = stage.getBoundingClientRect();
      return ["sel", "legend"].some((id) => {
        const node = $(id);
        if (!node.offsetWidth) return false;
        const b = node.getBoundingClientRect();
        const m = id === "legend" ? 44 : 24;     // room for the flash round a marker next to the legend
        return at.x > b.left - box.left - m && at.x < b.right - box.left + m && at.y > b.top - box.top - m && at.y < b.bottom - box.top + m;
      });
    }
    function focus(k) {
      const p = ENC[k].p, at = project(p[0], p[1], p[2]);
      if (at && at.x > 40 && at.x < width - 40 && at.y > 40 && at.y < height - 40 && !covered(at)) return;
      let az = Math.atan2(p[1], p[0]);
      while (az - cam.az > Math.PI) az -= 2 * Math.PI;
      while (az - cam.az < -Math.PI) az += 2 * Math.PI;
      camTarget = { az, el: clamp(0.8 * Math.asin(p[2] / Math.hypot(p[0], p[1], p[2])), -1.2, 1.2) };
      dirty = true;
    }
    function stepCam() {                    // one animation frame of that turn; true while still turning
      if (!camTarget) return false;
      const da = camTarget.az - cam.az, de = camTarget.el - cam.el;
      if (Math.abs(da) < 0.002 && Math.abs(de) < 0.002) { cam.az = camTarget.az; cam.el = camTarget.el; camTarget = null; }
      else { cam.az += da * 0.2; cam.el += de * 0.2; }
      applyCam();
      return true;
    }
    function resize() {
      width = Math.max(1, stage.clientWidth); height = Math.max(1, stage.clientHeight);
      renderer.setSize(width, height, false);
      camera.aspect = width / height;
      camera.updateProjectionMatrix();
      if (!userZoom) cam.dist = fitDistance();
      applyCam();
      dirty = true;
    }

    // ---- per-frame update ----
    const hlPrev = [];
    const ringFloor = clamp(60 / Math.max(1, E), 0.25, 0.62);   // how far an old ring fades
    // Where an object is between two computed frames. A straight line between the two cuts inside
    // the orbit (about 1.3 km too low halfway through a 38 s step), so a dot follows the cubic through
    // its four nearest computed positions; the build measures how far that is from SGP4 (M.interp).
    // Where there are not four it takes the straight line, put back at the distance from the Earth's
    // centre interpolated between the two frames. between_frames() in simulate.py is the same rule.
    function stencil(frames) {
      const f0 = F < 2 ? 0 : clamp(Math.floor(frames), 0, F - 2), a = F < 2 ? 0 : frames - f0;
      const s = clamp(f0 - 1, 0, Math.max(0, F - 4)), u = f0 + a - s;
      return { o0: f0 * N * 3, o1: (F < 2 ? f0 : f0 + 1) * N * 3, a, os: F < 4 ? -1 : s * N * 3,
        w0: -(u - 1) * (u - 2) * (u - 3) / 6, w1: u * (u - 2) * (u - 3) / 2,
        w2: -u * (u - 1) * (u - 3) / 2, w3: u * (u - 1) * (u - 2) / 6 };
    }
    function locate(st, i, out) {          // false where SGP4 gave no position
      const k = i * 3, a = st.o0 + k, b = st.o1 + k, n = N * 3;
      if (P[a] !== P[a] || P[b] !== P[b]) return false;
      if (st.os >= 0) {
        const c = st.os + k, x = st.w0 * P[c] + st.w1 * P[c + n] + st.w2 * P[c + 2 * n] + st.w3 * P[c + 3 * n];
        if (x === x) {
          out[0] = x;
          out[1] = st.w0 * P[c + 1] + st.w1 * P[c + n + 1] + st.w2 * P[c + 2 * n + 1] + st.w3 * P[c + 3 * n + 1];
          out[2] = st.w0 * P[c + 2] + st.w1 * P[c + n + 2] + st.w2 * P[c + 2 * n + 2] + st.w3 * P[c + 3 * n + 2];
          return true;
        }
      }
      const x = P[a] + (P[b] - P[a]) * st.a, y = P[a + 1] + (P[b + 1] - P[a + 1]) * st.a, z = P[a + 2] + (P[b + 2] - P[a + 2]) * st.a;
      const ra = Math.hypot(P[a], P[a + 1], P[a + 2]), rb = Math.hypot(P[b], P[b + 1], P[b + 2]), r = Math.hypot(x, y, z);
      const g = r > 0 ? (ra + (rb - ra) * st.a) / r : 1;
      out[0] = x * g; out[1] = y * g; out[2] = z * g;
      return true;
    }
    const spot = [0, 0, 0];
    let nowSt = stencil(0);
    function update(frames, t) {
      const f0 = F < 2 ? 0 : clamp(Math.floor(frames), 0, F - 2);
      nowSt = stencil(frames);
      for (let i = 0, k = 0; i < N; i++, k += 3) {
        if (locate(nowSt, i, spot)) { cur[k] = spot[0]; cur[k + 1] = spot[1]; cur[k + 2] = spot[2]; }
        else { cur[k] = cur[k + 1] = cur[k + 2] = 0; }      // hidden inside the Earth
      }
      objPos.needsUpdate = true;
      earth.rotation.z = gmstAt(frames);

      trails.visible = trailsOn;
      if (trailsOn) {
        // points along the trail: now, the last computed positions, and where the object was TRAIL steps ago
        const tailSt = stencil(Math.max(0, frames - TRAIL));
        for (let i = 0; i < N; i++) {
          let px = cur[i * 3], py = cur[i * 3 + 1], pz = cur[i * 3 + 2], ok = !(px === 0 && py === 0 && pz === 0);
          for (let m = 0; m < TRAIL; m++) {
            let qx, qy, qz;
            if (m < TRAIL - 1) {
              const o = (Math.max(0, f0 - m) * N + i) * 3;
              qx = P[o]; qy = P[o + 1]; qz = P[o + 2];
            } else if (locate(tailSt, i, spot)) {
              qx = spot[0]; qy = spot[1]; qz = spot[2];
            } else qx = qy = qz = NaN;
            if (qx !== qx) ok = false;
            const s = (i * TRAIL + m) * 6;
            if (ok) {
              trPos[s] = px; trPos[s + 1] = py; trPos[s + 2] = pz; trPos[s + 3] = qx; trPos[s + 4] = qy; trPos[s + 5] = qz;
            } else {
              trPos[s] = trPos[s + 1] = trPos[s + 2] = trPos[s + 3] = trPos[s + 4] = trPos[s + 5] = 0;
            }
            px = qx; py = qy; pz = qz;
          }
        }
        trAttr.needsUpdate = true;
      }

      for (const i of hlPrev) hl[i] = 0;
      hlPrev.length = 0;
      let nl = 0;
      for (let k = 0; k < E; k++) {
        const e = ENC[k], dt = t - e.t, em = k === selK || k === hovK ? 1 : 0;
        let vis = 0, pulse = 0;
        if (dt >= -1e-6) {
          vis = ringFloor + (1 - ringFloor) * Math.exp(-dt / 900);
          if (dt <= FLASH) pulse = 1 - Math.max(0, dt) / FLASH;
        } else if (em) vis = 0.45;                               // where the selected pair will pass
        encState[k * 3] = vis; encState[k * 3 + 1] = pulse; encState[k * 3 + 2] = em;
        const w = 1 - Math.abs(dt) / LEAD;
        if (w > 0 || em) {
          const ia = e.i * 3, ib = e.j * 3;
          const live = !(cur[ia] === 0 && cur[ia + 1] === 0 && cur[ia + 2] === 0) && !(cur[ib] === 0 && cur[ib + 1] === 0 && cur[ib + 2] === 0);
          if (live && w > 0) {
            const c = sevRGB[e.sev], b = 0.25 + 0.75 * w, s = nl * 6;
            lkPos[s] = cur[ia]; lkPos[s + 1] = cur[ia + 1]; lkPos[s + 2] = cur[ia + 2];
            lkPos[s + 3] = cur[ib]; lkPos[s + 4] = cur[ib + 1]; lkPos[s + 5] = cur[ib + 2];
            lkCol[s] = lkCol[s + 3] = c.r * b; lkCol[s + 1] = lkCol[s + 4] = c.g * b; lkCol[s + 2] = lkCol[s + 5] = c.b * b;
            nl++;
          }
          const h = em ? 1 : w;
          if (h > hl[e.i]) hl[e.i] = h;
          if (h > hl[e.j]) hl[e.j] = h;
          hlPrev.push(e.i, e.j);
        }
      }
      if (hovObj >= 0) { hl[hovObj] = 1; hlPrev.push(hovObj); }
      hlAttr.needsUpdate = true;
      encStateAttr.needsUpdate = true;
      lkGeo.setDrawRange(0, nl * 2);
      lkPosAttr.needsUpdate = true; lkColAttr.needsUpdate = true;
      setTracks(selK >= 0 ? selK : hovK);
    }

    // ---- screen positions ----
    const v = new THREE.Vector3();
    function project(x, y, z) {            // inertial km -> CSS px in the stage, or null when hidden
      v.set(x, z, -y);
      const c = camera.position, dx = v.x - c.x, dy = v.y - c.y, dz = v.z - c.z;
      const A = dx * dx + dy * dy + dz * dz, B = 2 * (c.x * dx + c.y * dy + c.z * dz), C = c.x * c.x + c.y * c.y + c.z * c.z - RE * RE;
      const disc = B * B - 4 * A * C;
      if (disc > 0) { const s = (-B - Math.sqrt(disc)) / (2 * A); if (s > 0 && s < 1) return null; }   // behind the Earth
      v.project(camera);
      if (v.z > 1 || v.z < -1) return null;
      return { x: (v.x + 1) / 2 * width, y: (1 - v.y) / 2 * height };
    }
    function place(node, x, y, z) {
      const p = project(x, y, z);
      node.hidden = !p;
      if (p) { node.style.left = p.x + "px"; node.style.top = p.y + "px"; }
    }
    function labels() {
      place($("pole"), 0, 0, POLE_LEN);
      const k = selK >= 0 ? selK : hovK;
      const ta = $("tag-a"), tb = $("tag-b");
      $("lg-pair").hidden = k < 0;
      if (k < 0) { ta.hidden = tb.hidden = true; return; }
      const e = ENC[k];
      ta.textContent = D.names[e.i]; tb.textContent = D.names[e.j];
      place(ta, cur[e.i * 3], cur[e.i * 3 + 1], cur[e.i * 3 + 2]);
      place(tb, cur[e.j * 3], cur[e.j * 3 + 1], cur[e.j * 3 + 2]);
      if (!ta.hidden && !tb.hidden) {
        // keep the two name tags apart when the objects are on top of each other
        const ya = parseFloat(ta.style.top), yb = parseFloat(tb.style.top), xa = parseFloat(ta.style.left), xb = parseFloat(tb.style.left);
        if (Math.abs(xa - xb) < 150 && Math.abs(ya - yb) < 20) {
          const mid = (ya + yb) / 2, up = ya <= yb;
          ta.style.top = (mid + (up ? -11 : 11)) + "px"; tb.style.top = (mid + (up ? 11 : -11)) + "px";
        }
      }
    }

    // ---- picking ----
    let hovObj = -1;
    function pick(mx, my) {
      let best = -1, bestD = 15 * 15;
      const t = simT();
      for (let k = 0; k < E; k++) {
        if (ENC[k].t > t + 1e-6 && k !== selK) continue;
        const p = project(ENC[k].p[0], ENC[k].p[1], ENC[k].p[2]);
        if (!p) continue;
        const d = (p.x - mx) * (p.x - mx) + (p.y - my) * (p.y - my);
        if (d < bestD) { bestD = d; best = k; }
      }
      if (best >= 0) return { enc: best };
      let obj = -1, objD = 8 * 8;
      for (let i = 0; i < N; i++) {
        if (cur[i * 3] === 0 && cur[i * 3 + 1] === 0 && cur[i * 3 + 2] === 0) continue;
        const p = project(cur[i * 3], cur[i * 3 + 1], cur[i * 3 + 2]);
        if (!p) continue;
        const d = (p.x - mx) * (p.x - mx) + (p.y - my) * (p.y - my);
        if (d < objD) { objD = d; obj = i; }
      }
      return obj >= 0 ? { obj } : null;
    }

    const dom = renderer.domElement;
    let drag = null, moved = false;
    dom.addEventListener("pointerdown", (ev) => {
      dom.setPointerCapture(ev.pointerId);
      camTarget = null;
      drag = { x: ev.clientX, y: ev.clientY, az: cam.az, el: cam.el };
      moved = false;
    });
    dom.addEventListener("pointermove", (ev) => {
      const rect = dom.getBoundingClientRect();
      if (drag) {
        const dx = ev.clientX - drag.x, dy = ev.clientY - drag.y;
        if (!moved && Math.abs(dx) + Math.abs(dy) < 4) return;
        moved = true;
        $("hint").classList.add("used");
        dom.classList.add("dragging");
        const rate = 0.0052 * clamp((cam.dist - RE) / (3.2 * RE), 0.15, 1.4);
        cam.az = drag.az - dx * rate;
        cam.el = clamp(drag.el + dy * rate, -1.5, 1.5);
        applyCam();
        hideTip();
        dirty = true;
        return;
      }
      const hit = pick(ev.clientX - rect.left, ev.clientY - rect.top);
      const obj = hit && hit.obj !== undefined ? hit.obj : -1;
      if (obj !== hovObj) { hovObj = obj; dirty = true; }
      setHover(hit && hit.enc !== undefined ? hit.enc : -1);
      if (hit && hit.enc !== undefined) showTip(encTip(ENC[hit.enc]), ev.clientX, ev.clientY, true);
      else if (obj >= 0) showTip(objTip(obj), ev.clientX, ev.clientY, true);
      else hideTip();
      dom.style.cursor = hit && hit.enc !== undefined ? "pointer" : "";
    });
    const release = (ev) => {
      if (!drag) return;
      drag = null;
      dom.classList.remove("dragging");
      if (!moved && ev.type === "pointerup") {
        const rect = dom.getBoundingClientRect();
        const hit = pick(ev.clientX - rect.left, ev.clientY - rect.top);
        select(hit && hit.enc !== undefined ? hit.enc : -1);
      }
    };
    dom.addEventListener("pointerup", release);
    dom.addEventListener("pointercancel", release);
    dom.addEventListener("pointerleave", () => { if (hovObj >= 0) { hovObj = -1; dirty = true; } setHover(-1); hideTip(); });
    dom.addEventListener("wheel", (ev) => {
      ev.preventDefault();
      cam.dist = clamp(cam.dist * Math.exp(ev.deltaY * 0.0012), RE * 1.25, RE * 14);
      userZoom = true;
      $("hint").classList.add("used");
      applyCam();
      hideTip();
      dirty = true;
    }, { passive: false });

    function objTip(i) {
      const box = document.createDocumentFragment();
      const line = el("div", "o");
      const sw = el("i", "sw"); sw.style.background = TYPE_COLORS[D.types[i]];
      line.append(sw, el("b", null, D.names[i]));
      const sub = el("div", "note", TYPE_LABEL[D.types[i]] + " · NORAD " + D.norad[i] + " · " + altText(i));
      box.append(line, sub);
      return box;
    }
    function altText(i) {                  // height above the engine's spherical Earth, at the playhead
      if (ALT_DIGITS !== ALT_DIGITS) return "height not shown: frames too far apart";
      return locate(nowSt, i, spot) ? toDigits(Math.hypot(spot[0], spot[1], spot[2]) - RE, ALT_DIGITS) + " km up" : "no position";
    }

    resetCam();
    if (window.ResizeObserver) new ResizeObserver(resize).observe(stage);
    window.addEventListener("resize", resize);
    resize();

    return {
      update, labels, resetCam, focus, stepCam,
      render() { renderer.render(scene, camera); },
      separation(e) {
        const a = [0, 0, 0], b = [0, 0, 0];
        if (!locate(nowSt, e.i, a) || !locate(nowSt, e.j, b)) return NaN;
        return Math.hypot(a[0] - b[0], a[1] - b[1], a[2] - b[2]);
      },
      // test hooks: the altitude text of an object's tooltip, where a ring or an object is on screen,
      // and where the globe puts a longitude and latitude
      altText,
      earthPoint(lonDeg, latDeg) {
        const uv = earthGeo.attributes.uv, pos = earthGeo.attributes.position;
        const u = (lonDeg + 180) / 360, w = (latDeg + 90) / 180;
        let best = 0, bestD = Infinity;
        for (let k = 0; k < uv.count; k++) {
          const d = (uv.getX(k) - u) * (uv.getX(k) - u) + (uv.getY(k) - w) * (uv.getY(k) - w);
          if (d < bestD) { bestD = d; best = k; }
        }
        scene.updateMatrixWorld(true);
        const p = new THREE.Vector3().fromBufferAttribute(pos, best).applyMatrix4(earth.matrixWorld);
        return { lon: uv.getX(best) * 360 - 180, lat: uv.getY(best) * 180 - 90, eci: [p.x, -p.z, p.y] };
      },
      encScreen(k) { return project(ENC[k].p[0], ENC[k].p[1], ENC[k].p[2]); },
      objScreen(i) { return project(cur[i * 3], cur[i * 3 + 1], cur[i * 3 + 2]); },
      cam,
      applyCam() { applyCam(); dirty = true; },
    };
  }

  // ------------------------------------------------------------------ //
  // Tooltip
  // ------------------------------------------------------------------ //
  const tip = $("tip");
  const ESTIMATE_NOTE = "SGP4 could not place this pair at its closest approach; these are the screen's straight-line estimates.";
  let tipAt = null;
  function showTip(content, x, y, onGlobe) {
    tip.replaceChildren(content);
    tip.style.display = "block";
    tipAt = { x, y, onGlobe: !!onGlobe };
    placeTip();
  }
  function placeTip() {
    if (!tipAt) return;
    const w = tip.offsetWidth, h = tip.offsetHeight, x = tipAt.x, y = tipAt.y, W = window.innerWidth, H = window.innerHeight;
    // A tooltip raised from the globe stays inside the stage and keeps off the two name tags and the
    // cards that lie over the globe: the note on the Earth's turn, the legend, the hint, the selection.
    const grown = (b, m) => ({ left: b.left - m, top: b.top - m, right: b.right + m, bottom: b.bottom + m });
    const tags = tipAt.onGlobe ? ["tag-a", "tag-b"].map($).filter((n) => !n.hidden).map((n) => grown(n.getBoundingClientRect(), 4)) : [];
    const cards = tipAt.onGlobe ? ["frame", "legend", "hint", "sel"].map($).filter((n) => n.offsetWidth && !n.classList.contains("used"))
      .map((n) => grown(n.getBoundingClientRect(), 6)) : [];
    const stage = tipAt.onGlobe ? $("stage").getBoundingClientRect() : null;
    const shared = (c, b) => Math.max(0, Math.min(c[0] + w, b.right) - Math.max(c[0], b.left)) * Math.max(0, Math.min(c[1] + h, b.bottom) - Math.max(c[1], b.top));
    // below the pointer in the upper half of the window, above it in the lower half; right before left.
    // From the globe also: level with the pointer, and pushed up against each tag and card, as long as
    // the tooltip stays within 60 px of the pointer and off it; the nearest place with nothing under it wins.
    const down = y + 16, up = y - h - 14, tops = y < H * 0.5 ? [down, up] : [up, down], lefts = [x + 16, x - w - 16];
    if (tipAt.onGlobe) {
      tops.push(y - h / 2);
      tags.concat(cards).forEach((b) => { tops.push(b.bottom, b.top - h); lefts.push(b.right, b.left - w); });
    }
    let best = null, bestCost = Infinity, n = 0;
    tops.forEach((top) => lefts.forEach((left) => {
      const c = [left, top];
      if (x > left - 12 && x < left + w + 12 && y > top - 12 && y < top + h + 12) return;      // would cover the pointer
      const inside = c[0] >= 8 && c[1] >= 8 && c[0] + w <= W - 8 && c[1] + h <= H - 8;
      const over = tags.concat(cards).reduce((a, b) => a + shared(c, b), 0) + (stage ? w * h - shared(c, stage) : 0);
      const away = Math.max(0, top - y - 16, y - top - h - 16) + Math.max(0, left - x - 16, x - left - w - 16);
      const cost = (inside && away <= 60 ? 0 : 1e7) + over + 2 * away + n++;
      if (cost < bestCost) { bestCost = cost; best = c; }
    }));
    tip.style.left = clamp(best[0], 8, Math.max(8, W - w - 8)) + "px";
    tip.style.top = clamp(best[1], 8, Math.max(8, H - h - 8)) + "px";
  }
  function hideTip() { tip.style.display = "none"; tipAt = null; }
  function encTip(e) {
    const box = document.createDocumentFragment();
    box.append(el("span", "label", "Close approach · T+" + clock(e.t) + " · " + utc(e.t) + " UTC"));
    [e.i, e.j].forEach((idx) => {
      const line = el("div", "o");
      const sw = el("i", "sw"); sw.style.background = TYPE_COLORS[D.types[idx]];
      line.append(sw, el("b", null, D.names[idx]), el("small", null, TYPE_LABEL[D.types[idx]].toLowerCase() + " · NORAD " + D.norad[idx]));
      box.append(line);
    });
    const table = el("table");
    [["Miss distance", km(e.miss) + " km"], ["Relative speed", speedText(e.rel) + " km/s"], ["Altitude", int(e.alt) + " km"]].forEach((pair) => {
      const tr = el("tr");
      tr.append(el("td", null, pair[0]), el("td", null, pair[1]));
      table.append(tr);
    });
    table.rows[0].cells[1].style.color = SEV_COLORS[e.sev];
    box.append(table);
    if (THR > OP) box.append(el("div", "note", e.op
      ? "Within the " + trim(OP, 2) + " km operational threshold."
      : "Outside the " + trim(OP, 2) + " km operational threshold: found only because this page screens at " + trim(THR, 2) + " km."));
    if (!e.sgp4) box.append(el("div", "note", ESTIMATE_NOTE));
    return box;
  }

  // ------------------------------------------------------------------ //
  // Selection and hover
  // ------------------------------------------------------------------ //
  function setHover(k) {
    if (k === hovK) return;
    if (hovK >= 0 && rows[hovK]) rows[hovK].classList.remove("hov");
    hovK = k;
    if (k >= 0 && rows[k]) rows[k].classList.add("hov");
    dirty = true;
  }
  function select(k) {
    if (k === selK) return;
    if (selK >= 0 && rows[selK]) rows[selK].classList.remove("sel");
    selK = k;
    const card = $("sel");
    card.hidden = k < 0;
    if (k >= 0) {
      const e = ENC[k];
      rows[k].classList.add("sel");
      needScroll = true;            // done in readouts(), once the row is on the list
      $("sel-a").textContent = D.names[e.i];
      $("sel-b").textContent = D.names[e.j];
      $("sel-a-s").textContent = TYPE_LABEL[D.types[e.i]] + " · NORAD " + D.norad[e.i];
      $("sel-b-s").textContent = TYPE_LABEL[D.types[e.j]] + " · NORAD " + D.norad[e.j];
      $("sel-miss").textContent = km(e.miss) + " km";
      $("sel-miss").style.color = SEV_COLORS[e.sev];
      $("sel-rel").textContent = speedText(e.rel) + " km/s";
      $("sel-alt").textContent = int(e.alt) + " km";
      $("sel-t").textContent = "T+" + clock(e.t);
      $("sel-utc").textContent = utc(e.t) + " UTC";
      const note = (THR > OP
        ? (e.op ? "Within the " + trim(OP, 2) + " km operational threshold." : "Outside the " + trim(OP, 2) + " km operational threshold.")
        : "") + (e.sgp4 ? "" : " " + ESTIMATE_NOTE);
      $("sel-note").textContent = note.trim();
      $("sel-note").hidden = !note.trim();
      $("hint").classList.add("used");
      if (G) G.focus(k);            // after the card is filled: the camera turns if the card would hide the event
    }
    dirty = true;
  }
  $("sel-x").addEventListener("click", () => select(-1));
  $("sel-go").addEventListener("click", () => { if (selK >= 0) goTo(ENC[selK].t); });

  // ------------------------------------------------------------------ //
  // Transport
  // ------------------------------------------------------------------ //
  const ICON_PLAY = '<svg viewBox="0 0 12 12"><path d="M2 1v10l9-5z"/></svg>';
  const ICON_PAUSE = '<svg viewBox="0 0 12 12"><rect x="2" y="1" width="3" height="10"/><rect x="7" y="1" width="3" height="10"/></svg>';
  const playBtn = $("play");
  function paintPlay() {
    const atEnd = tf >= F - 1 - 1e-9;
    playBtn.innerHTML = (playing ? ICON_PAUSE : ICON_PLAY) + "<span>" + (playing ? "Pause" : atEnd && F > 1 ? "Replay" : "Play") + "</span>";
    playBtn.setAttribute("aria-label", playing ? "Pause" : "Play");
  }
  function setPlaying(on) {
    if (on && tf >= F - 1 - 1e-9) tf = 0;
    if (on) $("hint").classList.add("used");      // the hint has done its job once the run is playing
    playing = on && F > 1;
    last = 0;
    paintPlay();
    dirty = true;
  }
  function seek(frames) { tf = clamp(frames, 0, F - 1); dirty = true; paintPlay(); }
  function goTo(t) { setPlaying(false); seek(t / STEP); }
  playBtn.addEventListener("click", () => setPlaying(!playing));
  if (F < 2) { playBtn.disabled = true; playBtn.title = "This build has a single frame (--frames 1), so there is nothing to play"; }
  // The close approach one step before or after the playhead, or -1. Several can be a fraction of a
  // second apart, so when the playhead sits on the selected one the step goes by position in the list.
  function stepTarget(dir) {
    const t = simT();
    let k = -1;
    if (selK >= 0 && Math.abs(ENC[selK].t - t) < 5e-4) k = selK + dir;
    else if (dir > 0) { for (let i = 0; i < E; i++) if (ENC[i].t > t + 1e-6) { k = i; break; } }
    else { for (let i = E - 1; i >= 0; i--) if (ENC[i].t < t - 1e-6) { k = i; break; } }
    return k >= 0 && k < E ? k : -1;
  }
  function stepEvent(dir) {
    const k = stepTarget(dir);
    if (k >= 0) { select(k); goTo(ENC[k].t); }
  }
  $("prev").addEventListener("click", () => stepEvent(-1));
  $("next").addEventListener("click", () => stepEvent(1));
  $("reset").addEventListener("click", () => { if (G) G.resetCam(); });
  $("trails").addEventListener("click", () => {
    trailsOn = !trailsOn;
    $("trails").classList.toggle("on", trailsOn);
    $("trails").setAttribute("aria-pressed", String(trailsOn));
    dirty = true;
  });
  if (!G) $("reset").disabled = true;
  if (!G || STATIC) { $("trails").disabled = true; $("trails").title = STATIC ? "This build has a single frame, so there are no trails" : $("trails").title; }
  // How much flight one second of playback shows at a given speed, and the same as a multiple of real time.
  const flightPerSecond = (s) => STEP * 1000 / M.frame_ms * s;
  const flightText = (rate) => (rate >= 1 ? duration(Math.round(rate)) : trim(rate, 2) + " s");
  const speedBtns = SPEEDS.map((s) => {
    const b = el("button", "btn" + (s === speed ? " on" : ""), s + "×");
    b.type = "button";
    b.disabled = STATIC;
    b.title = STATIC ? "This build has a single frame, so there is nothing to play" : "One second of playback shows " + flightText(flightPerSecond(s)) + " of flight";
    b.setAttribute("aria-pressed", String(s === speed));
    b.addEventListener("click", () => {
      speed = s;
      speedBtns.forEach((o, i) => { o.classList.toggle("on", SPEEDS[i] === s); o.setAttribute("aria-pressed", String(SPEEDS[i] === s)); });
      paintRate();
    });
    $("speeds").append(b);
    return b;
  });
  $("now-of").textContent = "of " + clock(SPAN);
  function paintRate() {
    if (STATIC) { $("rate").textContent = ""; return; }
    const rate = flightPerSecond(speed);        // both figures are the same number, rounded the same way
    $("rate").textContent = "At " + speed + "×, one second of playback shows " + flightText(rate) + " of flight (" + (rate >= 10 ? int(rate) : trim(rate, 2)) + "× real time)";
  }
  paintRate();

  window.addEventListener("keydown", (ev) => {
    const tag = ev.target && ev.target.tagName;
    if (/^(INPUT|SELECT|TEXTAREA)$/.test(tag)) return;
    if (ev.key === " " || ev.code === "Space") {
      if (/^(BUTTON|SUMMARY|A)$/.test(tag)) return;      // Space presses the focused button instead
      ev.preventDefault(); setPlaying(!playing);
    }
    else if (ev.key === "ArrowRight") { ev.preventDefault(); if (ev.shiftKey) stepEvent(1); else { setPlaying(false); seek(Math.floor(tf + 1e-6) + 1); } }
    else if (ev.key === "ArrowLeft") { ev.preventDefault(); if (ev.shiftKey) stepEvent(-1); else { setPlaying(false); seek(Math.ceil(tf - 1e-6) - 1); } }
    else if (ev.key === "Home") { ev.preventDefault(); setPlaying(false); seek(0); }
    else if (ev.key === "End") { ev.preventDefault(); setPlaying(false); seek(F - 1); }
    else if (ev.key === "Escape") { select(-1); }
  });

  // ------------------------------------------------------------------ //
  // Timeline chart: miss distance of every close approach against time
  // ------------------------------------------------------------------ //
  const tl = $("tl"), tg = tl.getContext("2d");
  const PADL = 46, PADR = 14, PADT = 9, PADB = 21;
  const DOT = 3, DIAMOND = 7;            // dot radius and diamond half-width, in px
  let tlW = 1, tlH = 1;
  const tx = (t) => PADL + (SPAN > 0 ? t / SPAN : 0) * (tlW - PADL - PADR);
  const ty = (m) => PADT + (1 - m / THR) * (tlH - PADT - PADB);
  function niceStep(range, target) {
    if (!(range > 0)) return 1;
    const raw = range / target, mag = Math.pow(10, Math.floor(Math.log10(raw)));
    for (const m of [1, 2, 2.5, 5, 10]) if (raw <= m * mag) return m * mag;
    return 10 * mag;
  }
  function sizeTL() {
    const ratio = Math.min(window.devicePixelRatio || 1, 2);
    tlW = Math.max(1, tl.clientWidth); tlH = Math.max(1, tl.clientHeight);
    tl.width = Math.round(tlW * ratio); tl.height = Math.round(tlH * ratio);
    tg.setTransform(ratio, 0, 0, ratio, 0, 0);
    dirty = true;
  }
  function drawTL() {
    const g = tg, t = simT(), x0 = PADL, x1 = tlW - PADR, y0 = PADT, y1 = tlH - PADB;
    g.clearRect(0, 0, tlW, tlH);
    g.fillStyle = "rgba(120,160,210,0.05)";
    g.fillRect(x0, y0, x1 - x0, y1 - y0);
    g.fillStyle = "rgba(92,200,255,0.09)";                       // the part of the run already played
    g.fillRect(x0, y0, tx(t) - x0, y1 - y0);
    g.font = "10.5px " + F_MONO;
    g.textBaseline = "middle";
    // y axis: miss distance. The top of the axis is the screening radius and always carries its label.
    // The ticks below it are evenly spaced: the smallest round step that leaves 13 px between labels
    // and divides the radius exactly (or, if no round step divides it, the smallest that fits).
    let ys = 0;
    for (let mag = Math.pow(10, Math.floor(Math.log10(THR)) - 2); mag <= THR && !ys; mag *= 10) {
      for (const m of [1, 2, 2.5, 5]) {
        const s = m * mag, parts = THR / s;
        if (s * (y1 - y0) / THR >= 13 && Math.abs(parts - Math.round(parts)) < 1e-9) { ys = s; break; }
      }
    }
    if (!ys) ys = niceStep(THR, Math.max(2, Math.floor((y1 - y0) / 17)));
    g.textAlign = "right";
    const yTick = (m, text) => {
      const y = Math.round(ty(m)) + 0.5;
      g.strokeStyle = "rgba(120,160,210,0.13)"; g.lineWidth = 1;
      g.beginPath(); g.moveTo(x0, y); g.lineTo(x1, y); g.stroke();
      g.fillStyle = C_MUTED;
      g.fillText(text, x0 - 6, y);
    };
    for (let n = 0; n * ys < THR - 1e-9; n++) if (ty(n * ys) - ty(THR) >= 12) yTick(n * ys, trim(n * ys, 2));
    yTick(THR, trim(THR, 2) + " km");
    // x axis: minutes since the start
    const xs = niceStep(SPAN / 60, Math.max(3, Math.floor((x1 - x0) / 90)));
    g.textAlign = "center"; g.textBaseline = "top";
    for (let m = 0; m * 60 <= SPAN + 1e-6; m += xs) {
      const x = Math.round(tx(m * 60)) + 0.5;
      g.strokeStyle = "rgba(120,160,210,0.13)";
      g.beginPath(); g.moveTo(x, y0); g.lineTo(x, y1 + 3); g.stroke();
      g.fillStyle = C_MUTED;
      g.fillText(m === 0 ? "T+0" : trim(m, 1) + " min", Math.max(x, x0 + 10), y1 + 8);
    }
    // operational threshold: a shaded band from 0 up to a dashed line, labelled inside the band
    if (THR > OP) {
      const y = Math.round(ty(OP)) + 0.5;
      g.fillStyle = "rgba(219,230,245,0.09)";
      g.fillRect(x0, y, x1 - x0, y1 - y);
      g.strokeStyle = "rgba(219,230,245,0.75)"; g.lineWidth = 1; g.setLineDash([5, 4]);
      g.beginPath(); g.moveTo(x0, y); g.lineTo(x1, y); g.stroke();
      g.setLineDash([]);
      // the label sits under the line where no close approach is in its way, tried from the right end
      // leftwards; if the full wording fits nowhere, the short one is used (the caption names the line too)
      let text = "", lx = 0, least = Infinity;
      [trim(OP, 2) + " km operational threshold", trim(OP, 2) + " km"].some((cand) => {
        const w = g.measureText(cand).width;
        for (let c = x1 - 4 - w; c >= x0 + 6; c -= 6) {
          let n = 0;
          for (let k = 0; k < E; k++) {
            // keep 12 px between the label and the outline of any marker (a diamond is wider than a dot)
            const ex = tx(ENC[k].t), ey = ty(ENC[k].miss), r = (ENC[k].op ? DIAMOND : DOT) + 12, v = (ENC[k].op ? DIAMOND : DOT) + 3;
            if (ex > c - r && ex < c + w + r && ey > y + 2 - v && ey < y + 15 + v) n++;
          }
          if (n < least) { least = n; lx = c; text = cand; }
          if (n === 0) return true;
        }
        return false;
      });
      g.textAlign = "left"; g.textBaseline = "top";
      g.fillStyle = C_TEXT;
      g.fillText(text, lx, y + 2);
    }
    // close approaches
    for (let k = 0; k < E; k++) {
      const e = ENC[k], x = tx(e.t), y = ty(e.miss), done = e.t <= t + 1e-6, hot = k === selK || k === hovK;
      const marked = e.op && THR > OP;            // inside the operational threshold: same diamond as on the globe
      g.globalAlpha = done ? 1 : 0.75;
      g.beginPath(); g.arc(x, y, done ? DOT : DOT - 0.5, 0, Math.PI * 2);
      if (done) { g.fillStyle = SEV_COLORS[e.sev]; g.fill(); }
      else { g.strokeStyle = SEV_COLORS[e.sev]; g.lineWidth = 1.3; g.stroke(); }
      if (marked) {
        g.beginPath(); g.moveTo(x, y - DIAMOND); g.lineTo(x + DIAMOND, y); g.lineTo(x, y + DIAMOND); g.lineTo(x - DIAMOND, y); g.closePath();
        g.strokeStyle = SEV_COLORS[e.sev]; g.lineWidth = 1.4; g.stroke();
      }
      g.globalAlpha = 1;
      if (hot) { g.strokeStyle = "#fff"; g.lineWidth = 1.6; g.beginPath(); g.arc(x, y, marked ? DIAMOND + 3 : 6.5, 0, Math.PI * 2); g.stroke(); }
    }
    // playhead
    const px = Math.round(tx(t)) + 0.5;
    g.strokeStyle = C_ACCENT; g.lineWidth = 1.5;
    g.beginPath(); g.moveTo(px, y0 - 3); g.lineTo(px, y1); g.stroke();
    g.fillStyle = C_ACCENT;
    g.beginPath(); g.moveTo(px - 5, y0 - 9); g.lineTo(px + 5, y0 - 9); g.lineTo(px, y0 - 1); g.closePath(); g.fill();
    tl.setAttribute("aria-valuemin", "0");
    tl.setAttribute("aria-valuemax", String(Math.round(SPAN)));
    tl.setAttribute("aria-valuenow", String(Math.round(t)));
    tl.setAttribute("aria-valuetext", "T+" + clock(t));
  }
  function tlHit(ev) {
    const rect = tl.getBoundingClientRect(), mx = ev.clientX - rect.left, my = ev.clientY - rect.top;
    let best = -1, bestD = 8 * 8;
    for (let k = 0; k < E; k++) {
      const dx = tx(ENC[k].t) - mx, dy = ty(ENC[k].miss) - my, d = dx * dx + dy * dy;
      if (d < bestD) { bestD = d; best = k; }
    }
    return { k: best, t: clamp((mx - PADL) / Math.max(1, tlW - PADL - PADR), 0, 1) * SPAN };
  }
  let scrub = false;
  tl.addEventListener("pointerdown", (ev) => {
    const hit = tlHit(ev);
    if (hit.k >= 0) { select(hit.k); goTo(ENC[hit.k].t); return; }
    tl.setPointerCapture(ev.pointerId);
    scrub = true;
    hideTip();
    goTo(hit.t);
  });
  tl.addEventListener("pointermove", (ev) => {
    const hit = tlHit(ev);
    if (scrub) { goTo(hit.t); return; }
    setHover(hit.k);
    if (hit.k >= 0) showTip(encTip(ENC[hit.k]), ev.clientX, ev.clientY); else hideTip();
  });
  const endScrub = () => { scrub = false; };
  tl.addEventListener("pointerup", endScrub);
  tl.addEventListener("pointercancel", endScrub);
  tl.addEventListener("pointerleave", () => { if (!scrub) { setHover(-1); hideTip(); } });
  if (window.ResizeObserver) new ResizeObserver(sizeTL).observe(tl);
  window.addEventListener("resize", sizeTL);
  sizeTL();

  // ------------------------------------------------------------------ //
  // Live readouts
  // ------------------------------------------------------------------ //
  function readouts() {
    const t = simT(), f = clamp(Math.round(tf), 0, F - 1);
    setText("s-time", utc(t) + " UTC");
    setText("s-time-s", "T+" + clock(t) + " of " + clock(SPAN));
    setText("s-time-d", utcDate(t));
    setText("now-t", "T+" + clock(t));
    setText("s-obj", int(D.live[f]));
    setText("s-obj-s", (D.live[f] < N ? "of " + int(N) + ": " : "") + M.type_counts.map((c, code) => (c ? int(c) + " " + TYPE_PLURAL[code] : "")).filter(Boolean).join(", "));
    setText("s-obj-x", D.live[f] < N ? int(N - D.live[f]) + " without an SGP4 position at this step" : "");

    const n = countSoFar(t);
    if (n !== shown) {
      for (let k = Math.min(n, shown); k < Math.max(n, shown); k++) rows[k].hidden = k >= n;
      shown = n;
    }
    $("empty").hidden = n > 0;
    let nOp = 0;
    for (let k = 0; k < n; k++) if (ENC[k].op) nOp++;
    if (STATIC) {
      // one instant: nothing was screened, so the card says that instead of showing a zero
      setText("s-enc", "\u2013");
      setText("s-enc-s", "not screened in this build");
      setText("s-enc-o", "one instant has no closest approach");
      setText("list-n", "not screened");
      setText("s-pair-l", "Pairs within " + trim(THR, 2) + " km");
      setText("s-pair", int(D.cand[f]));
      setText("s-pair-s", "of " + int(D.brute[f]) + " possible");
      setText("s-pair-o", "at this instant");
    } else {
      setText("s-enc", int(n));
      setText("s-enc-s", "so far, of " + int(E) + " in this run");
      setText("s-enc-o", THR > OP ? int(nOp) + " within " + trim(OP, 2) + " km" : "");
      setText("list-n", int(n) + " of " + int(E));
      setText("s-pair", int(D.cand[f]));
      setText("s-pair-s", "of " + int(D.brute[f]) + " possible");
      setText("s-pair-o", "KD\u2011tree skips " + int(D.brute[f] - D.cand[f]));
    }

    if (G) {
      const turned = (gmstAt(tf) - D.gmst[0]) * 180 / Math.PI;
      const frame = $("frame");
      if (frame.dataset.v !== turned.toFixed(1)) {
        frame.dataset.v = turned.toFixed(1);
        frame.replaceChildren("Inertial view · the Earth has turned ", el("b", null, turned.toFixed(1) + "°"), " east under the orbits");
      }
    }
    if (needScroll && selK >= 0 && !rows[selK].hidden) {
      // Bring the selected row into view by scrolling the list only. scrollIntoView would also scroll
      // the page where the panels are stacked (narrow windows), away from the globe and the card.
      const list = $("list"), row = rows[selK], top = row.offsetTop, bottom = top + row.offsetHeight;
      if (top < list.scrollTop) list.scrollTop = top;
      else if (bottom > list.scrollTop + list.clientHeight) list.scrollTop = bottom - list.clientHeight;
      needScroll = false;
    }
    if (selK >= 0) {
      const e = ENC[selK], dt = t - e.t;
      // "at closest approach": the miss distance, carried over the fraction of a second either side at
      // the relative speed. Otherwise the distance between the two dots, to the digits they are good for.
      // Where that is fewer than two decimals (a build with few frames) the same straight line through
      // the pass is kept for the whole seconds either side that the build found it good for (M.interp.line_s).
      const near = Math.abs(dt) < 0.5;
      const line = near || (e.sgp4 && !(SEP_DIGITS >= 2) && Math.abs(dt) <= M.interp.line_s);
      const sep = line ? Math.hypot(e.miss, e.rel * dt) : (G ? G.separation(e) : NaN);
      const when = near ? "at closest approach" : dt < 0 ? "closing, " + duration(-dt) + " to go" : "opening, " + duration(dt) + " after";
      $("sel-go").hidden = near;
      setText("sel-sep", sep === sep && (line || SEP_DIGITS === SEP_DIGITS)
        ? (line ? km(sep) : toDigits(sep, sep < 100 ? SEP_DIGITS : Math.min(0, SEP_DIGITS))) + " km" : "not available");
      setText("sel-when", when);
    }
    $("prev").disabled = stepTarget(-1) < 0;
    $("next").disabled = stepTarget(1) < 0;
  }

  // ------------------------------------------------------------------ //
  // Main loop
  // ------------------------------------------------------------------ //
  let last = 0;
  function tick(now) {
    if (playing) {
      if (last) {
        tf += Math.min(250, now - last) / M.frame_ms * speed;
        if (tf >= F - 1) { tf = F - 1; playing = false; paintPlay(); }
        dirty = true;
      }
      last = now;
    }
    if (G && G.stepCam()) dirty = true;
    if (dirty) {
      dirty = false;
      if (G) { G.update(tf, simT()); G.render(); G.labels(); placeTip(); }
      readouts();
      drawTL();
    }
    requestAnimationFrame(tick);
  }
  paintPlay();
  requestAnimationFrame(tick);

  // For checks and screenshots: open the page with #hooks to drive it from the browser console.
  if (/hooks/.test(location.hash)) window.SIM = {
    data: D,
    get frame() { return tf; },
    seek(frames) { setPlaying(false); seek(frames); },
    goTo, select, play() { setPlaying(true); }, pause() { setPlaying(false); },
    scene: G,
  };
})();
</script>
</body>
</html>
"""


def parse_start(text: str) -> datetime:
    """Parse ``--start`` as a UTC time (ISO 8601; a trailing Z is accepted)."""
    try:
        stamp = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError(
            f"{text!r} is not an ISO 8601 time such as 2026-12-12T16:00:00Z"
        ) from exc
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return stamp.astimezone(timezone.utc)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="simulate",
        description="Animated 3D orbital playback with close-approach flashes.",
    )
    parser.add_argument(
        "--objects", type=int, default=1200,
        help="Objects to animate (default: 1200). Large values slow the page.",
    )
    parser.add_argument(
        "--minutes", type=float, default=95.0,
        help="Simulated span; 95 min is about one LEO orbit (default: 95).",
    )
    parser.add_argument(
        "--frames", type=int, default=150,
        help="Animation frames across the span (default: 150).",
    )
    parser.add_argument(
        "--threshold", type=float, default=25.0,
        help="Screening radius in km. Wider than the 5 km operational "
             "threshold so the animation actually shows events (default: 25).",
    )
    parser.add_argument(
        "--min-rel-speed", type=float, default=config.MIN_RELATIVE_SPEED_KM_S,
        help="Co-orbiting filter, as in the main pipeline.",
    )
    parser.add_argument(
        "--frame-ms", type=int, default=60,
        help="Milliseconds per frame when playing at 1x (default: 60).",
    )
    parser.add_argument(
        "--sample", choices=("first", "spread"), default="first",
        help="Which objects to animate: the first --objects in catalogue order "
             "(default), or the same number spread evenly through the catalogue.",
    )
    parser.add_argument(
        "--start", type=parse_start, default=None,
        help="UTC start time, ISO 8601, taken to the whole second (default: "
             "now). Fix it to rebuild the same run. The count of catalogue "
             "objects, and after some days the objects themselves, can still "
             "change: the catalogue's age filter counts from the time of the "
             "build.",
    )
    parser.add_argument(
        "--output", default="simulation.html", help="HTML file to write.",
    )
    parser.add_argument(
        "--cdn", action="store_true",
        help="Load the 3D library (three.js) from a CDN instead of inlining it. "
             "The page then needs internet to open.",
    )
    parser.add_argument("--open", action="store_true", help="Open when done.")
    args = parser.parse_args(argv)
    if args.frames < 1:
        parser.error("--frames must be at least 1")
    if args.minutes <= 0 or args.threshold <= 0 or args.frame_ms <= 0:
        parser.error("--minutes, --threshold and --frame-ms must be positive")
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    sim = simulate(
        n_objects=args.objects,
        minutes=args.minutes,
        n_frames=args.frames,
        threshold_km=args.threshold,
        min_rel_speed_kms=args.min_rel_speed,
        sample=args.sample,
        start=args.start,
    )
    found, raw_count = sim["total_detected"], sim["raw_detections"]
    log.info(
        "Found %d close %s (%d step %s) across %d %s.",
        found, "approach" if found == 1 else "approaches",
        raw_count, "detection" if raw_count == 1 else "detections",
        sim["n_frames"], "frame" if sim["n_frames"] == 1 else "frames",
    )
    if sim["single_instant"]:
        log.info(
            "One frame is one instant, so nothing was screened; %d %s within "
            "%.3g km at that instant.",
            sim["candidates"][0], "pair is" if sim["candidates"][0] == 1 else "pairs are",
            args.threshold,
        )
    dropped = sim["passes_outside"] + sim["passes_over"] + sim["passes_slow"]
    if dropped:
        log.info(
            "Set aside %d of %d %s: %d with the closest point outside the run, "
            "%d that SGP4 puts beyond %.3g km, %d below the co-orbiting speed.",
            dropped, sim["passes"], "pass" if sim["passes"] == 1 else "passes",
            sim["passes_outside"], sim["passes_over"], args.threshold, sim["passes_slow"],
        )
    if sim["worst_check_km"] is not None:
        log.info(
            "Close approaches are SGP4 values; the screen's straight-line miss "
            "distances were within %.3f km of them (%d of %d resolved).",
            math.ceil(sim["worst_check_km"] * 1000 - 1e-9) / 1000,  # rounded up, as on the page
            found - sim["unresolved"], found,
        )
    if sim["interp"]["samples"]:
        log.info(
            "Between frames the page's positions are within %.3f km of SGP4 "
            "(checked halfway through every step: %d positions, %d of them on "
            "the straight-line fallback).",
            math.ceil(sim["interp"]["pos_km"] * 1000 - 1e-9) / 1000,
            sim["interp"]["samples"], sim["interp"]["straight"],
        )
    if sim["slow_pairs"]:
        log.info(
            "The co-orbiting filter (%.3g km/s) removed %d %s within %.3g km.",
            args.min_rel_speed, sim["slow_pairs"],
            "pair" if sim["slow_pairs"] == 1 else "pairs", args.threshold,
        )
    ages = sim["epoch_age_days"]
    if ages and abs(ages["median"]) > config.MAX_EPOCH_AGE_DAYS:
        log.warning(
            "The run starts %.1f days %s the median element-set epoch, beyond the "
            "%.0f-day limit the catalogue filter uses. SGP4 positions that far "
            "from the epoch are not reliable; the page carries the same warning.",
            abs(ages["median"]), "after" if ages["median"] > 0 else "before",
            config.MAX_EPOCH_AGE_DAYS,
        )

    payload = build_payload(sim, args.threshold, args.min_rel_speed, args.frame_ms)
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(render_page(payload, cdn=args.cdn), encoding="utf-8")
    size_mb = output.stat().st_size / (1024 * 1024)
    log.info(
        "Wrote %s (%.1f MB, %d %s).", output, size_mb, sim["n_frames"],
        "frame" if sim["n_frames"] == 1 else "frames",
    )

    if args.open:
        import webbrowser

        webbrowser.open(output.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
