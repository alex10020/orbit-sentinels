"""Orbital Sentinel -- run the boids avoidance layer (analysis/boids/boids.py) on real populations.

Scenarios
  today             the 9 Dec 2026 snapshot: on-orbit, LEO, screenable, near-circular objects
  2028_linear       today's agents scaled per group to the Dec 2028 linear forecast
  2028_exponential  same, exponential forecast
Each scenario runs twice: steering OFF (pure layer 1, the baseline) and steering ON.

2028 populations: a group that grows gets clones of its own agents, each rotated
along its parent's great circle by a random phase (seeded), so new objects live
in the shells and planes the group already uses (a clone never starts within
50 km of another agent); a group that shrinks loses randomly chosen agents.
UNKNOWN and analyst objects are held flat.  Random phases ignore the designed
phasing of a constellation, so 2028 same-altitude crossings are a pessimistic case.

Every shell is simulated for --hours after a warm-up of one separation horizon
(not counted), with dt = 10 s; shells are independent and run in parallel.

    python analysis/boids/run_boids.py                       # all scenarios, 4 h each: ~4.5 min on 12 cores
    python analysis/boids/run_boids.py --hours 1 --scenarios today
    python analysis/boids/run_boids.py --write-fixture       # regenerate fixture_small.json

Database: PostgreSQL orbital_sentinel; the PG* variables come from the repo's .env (loaded via dotenv).
Orbital data: U.S. Space Command, via Space-Track.org.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pandas as pd

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
sys.path.insert(0, str(HERE))
import boids as B  # noqa: E402

RUN_ID = "20261209T170441Z"
OUT = REPO / "analysis" / "output" / "boids_20261209"
FORECAST = REPO / "analysis" / "output" / "forecast_20261209" / "forecast_summary.json"
SCALED_GROUPS = ["STARLINK", "OTHER CONSTELLATIONS", "OTHER PAYLOADS", "ROCKET BODIES", "DEBRIS"]
FLOCKS = ("STARLINK", "ONEWEB", "KUIPER", "QIANFAN", "HULIANWANG")   # flock = constellation name prefix
PAIR_KEYS = ("payload_x_payload", "payload_x_nonmanoeuvrable", "nonmanoeuvrable_x_nonmanoeuvrable")
SEED = 20261209
CLONE_MIN_KM = 50.0   # a synthetic 2028 agent never starts closer than this to another agent


# --------------------------------------------------------------------------- #
# Population
# --------------------------------------------------------------------------- #
def connect():
    import psycopg
    from dotenv import load_dotenv
    load_dotenv(REPO / ".env")   # PG* connection variables; never read or printed here
    return psycopg.connect(dbname="orbital_sentinel")


def load_snapshot(run_id: str = RUN_ID):
    """Screenable objects with their element sets, the window start, and the engine's sub-1 km alerts."""
    q_obj = """
        SELECT s.norad_cat_id, s.object_name, s.object_type, s.object_id, s.periapsis_km, s.apoapsis_km,
               s.eccentricity, e.tle_line1, e.tle_line2
        FROM v_screenable_object s JOIN element_set e ON e.gp_id = s.gp_id
        WHERE s.engine_run_id = %s"""
    q_al = """SELECT norad_1, norad_2, miss_distance_km, altitude_km FROM conjunction_alert
              WHERE engine_run_id = %s AND miss_distance_km < 1"""
    with connect() as c, c.cursor() as cur:
        cur.execute("SELECT window_start_utc, window_hours FROM engine_run WHERE engine_run_id = %s", (run_id,))
        t0, window_h = cur.fetchone()
        cur.execute(q_obj, (run_id,))
        cols = [d.name for d in cur.description]
        obj = pd.DataFrame(cur.fetchall(), columns=cols)
        cur.execute(q_al, (run_id,))
        al = pd.DataFrame(cur.fetchall(), columns=["norad_1", "norad_2", "miss_km", "alt_km"])
    for c_ in ("periapsis_km", "apoapsis_km", "eccentricity"):
        obj[c_] = obj[c_].astype(float)
    return obj, al, t0, float(window_h)


def assign_groups(obj: pd.DataFrame) -> pd.Series:
    """Forecast groups, with the same rules as analysis/forecast_2028.py."""
    import importlib.util
    spec = importlib.util.spec_from_file_location("forecast_2028", REPO / "analysis" / "forecast_2028.py")
    fmod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fmod)   # reuse its group rules without copying them
    assign_group = fmod.assign_group
    df = pd.DataFrame({"otype": obj.object_type.fillna("UNKNOWN"), "name": obj.object_name.fillna(""),
                       "launch_id": obj.object_id.fillna("").str[:8]})
    df["analyst"] = obj.norad_cat_id.between(80000, 89999) | (obj.norad_cat_id >= 270000)
    return assign_group(df)


def build_agents(obj: pd.DataFrame, t0, prm: dict) -> tuple[pd.DataFrame, dict]:
    """Near-circular objects -> agents on their shell sphere, initialised from SGP4 at t0."""
    from sgp4.api import Satrec, SatrecArray, jday
    obj = obj.copy()
    obj["mean_alt"] = (obj.periapsis_km + obj.apoapsis_km) / 2
    circ = (obj.eccentricity < prm["ecc_max"]) | ((obj.apoapsis_km - obj.periapsis_km) < prm["dq_max_km"])
    dropped = {"not_near_circular": obj[~circ].object_type.value_counts().to_dict()}
    obj = obj[circ].reset_index(drop=True)

    sats = SatrecArray([Satrec.twoline2rv(a, b) for a, b in zip(obj.tle_line1, obj.tle_line2)])
    jd, fr = jday(t0.year, t0.month, t0.day, t0.hour, t0.minute, t0.second + t0.microsecond * 1e-6)
    err, r, v = sats.sgp4(np.array([jd]), np.array([fr]))
    ok = (err[:, 0] == 0) & np.isfinite(r[:, 0]).all(axis=1)
    dropped["sgp4_error"] = int((~ok).sum())
    obj, r, v = obj[ok].reset_index(drop=True), r[ok, 0], v[ok, 0]

    k = np.floor(obj.mean_alt.values / prm["shell_km"]).astype(int)
    mid = (k + 0.5) * prm["shell_km"]
    radius = B.RE + mid
    # speed on the shell keeps each object's own circular period (rate at its own mean altitude)
    speed = radius * np.sqrt(B.MU / (B.RE + obj.mean_alt.values) ** 3)
    p, vv = B.to_shell(r, v, radius, speed)

    obj["group"] = assign_groups(obj).values
    name = obj.object_name.fillna("")
    flock = np.full(len(obj), -1)
    for gi, pre in enumerate(FLOCKS):
        flock[(obj.object_type == "PAYLOAD").values & name.str.startswith(pre).values] = gi
    ag = pd.DataFrame({
        "norad": obj.norad_cat_id.values, "name": name.values, "otype": obj.object_type.values,
        "group": obj.group.values, "flock": flock, "shell": k, "shell_mid_km": mid, "radius": radius,
        "speed": speed, "mean_alt": obj.mean_alt.values, "payload": (obj.object_type == "PAYLOAD").values,
        "clone": False,
        "px": p[:, 0], "py": p[:, 1], "pz": p[:, 2], "vx": vv[:, 0], "vy": vv[:, 1], "vz": vv[:, 2]})
    return ag, dropped


def scale_population(ag: pd.DataFrame, factors: dict, seed: int) -> pd.DataFrame:
    """Clone (rotated by a random phase on the parent's great circle) or drop agents per group."""
    rng = np.random.default_rng(seed)
    parts = [ag[~ag.group.isin(factors)]]
    for g, f in factors.items():
        d = ag[ag.group == g]
        if f >= 1:
            n_add = int(round((f - 1) * len(d)))
            par = d.iloc[rng.integers(0, len(d), n_add)].copy()
            phase = rng.uniform(0, 2 * np.pi, n_add)
            p, v = par[["px", "py", "pz"]].values, par[["vx", "vy", "vz"]].values
            # rotating by `phase` radians = flying for phase * R / |v| seconds along layer 1
            p2, v2 = B.rotate(p, v, par.radius.values, par.speed.values, phase * par.radius.values / par.speed.values)
            par[["px", "py", "pz"]], par[["vx", "vy", "vz"]] = p2, v2
            par["clone"], par["norad"] = True, -1
            parts += [d, par]
        else:
            keep = rng.permutation(len(d))[: int(round(f * len(d)))]
            parts.append(d.iloc[np.sort(keep)])
    return space_clones(pd.concat(parts, ignore_index=True), rng)


def space_clones(pop: pd.DataFrame, rng, min_km: float = CLONE_MIN_KM, max_rounds: int = 100) -> pd.DataFrame:
    """Re-draw the phase of any clone that starts within min_km of another agent.

    A clone dropped next to an existing satellite of the same plane would fly beside it forever
    (near-zero relative speed) and keep its separation rule switching on and off; real operators
    do not insert satellites like that.
    """
    from scipy.spatial import cKDTree
    pop = pop.copy()
    cols_p, cols_v = ["px", "py", "pz"], ["vx", "vy", "vz"]
    cl = pop.clone.values
    for _ in range(max_rounds):
        pairs = cKDTree(pop[cols_p].values).query_pairs(min_km, output_type="ndarray")
        bad = np.unique(np.concatenate([pairs[cl[pairs[:, 0]], 0], pairs[cl[pairs[:, 1]], 1]])) if len(pairs) else []
        if len(bad) == 0:
            break
        d = pop.iloc[bad]
        phase = rng.uniform(0, 2 * np.pi, len(bad))
        p2, v2 = B.rotate(d[cols_p].values, d[cols_v].values, d.radius.values, d.speed.values,
                          phase * d.radius.values / d.speed.values)
        pop.iloc[bad, [pop.columns.get_loc(c) for c in cols_p]] = p2
        pop.iloc[bad, [pop.columns.get_loc(c) for c in cols_v]] = v2
    return pop


# --------------------------------------------------------------------------- #
# One shell, one mode
# --------------------------------------------------------------------------- #
def simulate_shell(task: dict) -> dict:
    """Run one shell; return counts after the warm-up.  Executed in worker processes.

    Warm-up: nothing is counted during the first `horizon_s` of simulated time, so encounters
    that are already imminent at the snapshot (no time to react) do not bias either mode.
    """
    t_wall = time.perf_counter()
    a, prm, n_steps, steering = task["arrays"], task["params"], task["steps"], task["steering"]
    warm = task["warmup_steps"]
    payload = a["payload"]
    steer = payload & steering
    st = B.create_state(a["pos"], a["vel"], a["radius"], a["shell"], steer, a["flock"], a["speed"], prm)
    n = st.n
    passes = dict.fromkeys(PAIR_KEYS, 0)
    keys, episodes, active_steps, passes_alt = [], 0, 0, 0
    dv0 = np.zeros(n)
    for k in range(warm + n_steps):
        o = B.step(st)
        if k < warm:
            dv0 = st.dv.copy()
            continue
        ci, cj = o["close_i"], o["close_j"]
        if len(ci):
            np_ = payload[ci].astype(int) + payload[cj].astype(int)     # payloads in the pair: 2, 1, 0
            passes["payload_x_payload"] += int((np_ == 2).sum())
            passes["payload_x_nonmanoeuvrable"] += int((np_ == 1).sum())
            passes["nonmanoeuvrable_x_nonmanoeuvrable"] += int((np_ == 0).sum())
            keys.append(ci * n + cj)
            # diagnostic: would it still be a close pass with the two real mean altitudes put back?
            passes_alt += int((np.hypot(o["close_miss"], a["alt"][ci] - a["alt"][cj]) < prm["d_alarm_km"]).sum())
        episodes += o["new_manoeuvres"]
        active_steps += o["manoeuvring"]
    keys = np.concatenate(keys) if keys else np.zeros(0, int)
    dv = st.dv - dv0
    return {
        "scenario": task["scenario"], "mode": "on" if steering else "off", "shell": int(task["shell"]),
        "agents": n, "manoeuvrable": int(payload.sum()), "clones": int(a["clone"].sum()),
        "passes": passes, "passes_with_altitude": passes_alt, "unique_pairs": int(len(np.unique(keys))),
        "episodes": int(episodes), "active_agent_steps": int(active_steps),
        "dv_m_s": float(dv.sum()), "agents_manoeuvred": int((dv > 0).sum()),
        "max_offset_km": float(B._norm(st.offset()).max()) if n else 0.0,
        "wall_s": time.perf_counter() - t_wall,
    }


def shell_tasks(pop: pd.DataFrame, scenario: str, prm: dict, n_steps: int) -> list[dict]:
    tasks = []
    for k, d in pop.groupby("shell"):
        if len(d) < 2:
            continue
        arrays = {"pos": d[["px", "py", "pz"]].values, "vel": d[["vx", "vy", "vz"]].values,
                  "radius": d.radius.values, "speed": d.speed.values, "shell": d.shell.values,
                  "flock": d.flock.values, "payload": d.payload.values, "clone": d.clone.values,
                  "alt": d.mean_alt.values}
        warm = int(np.ceil(prm["horizon_s"] / prm["dt_s"]))
        for steering in (False, True):
            tasks.append({"scenario": scenario, "shell": k, "arrays": arrays, "params": prm, "steps": n_steps,
                          "warmup_steps": warm, "steering": steering,
                          "cost": len(d) ** 2 * (8 if steering else 1)})
    return tasks


# --------------------------------------------------------------------------- #
# Aggregation, outputs
# --------------------------------------------------------------------------- #
def aggregate(res: list[dict], pop: pd.DataFrame, sim_s: float, dt: float, wall: float) -> tuple[dict, pd.DataFrame]:
    per_day = 86400.0 / sim_s
    off = {r["shell"]: r for r in res if r["mode"] == "off"}
    on = {r["shell"]: r for r in res if r["mode"] == "on"}
    rows = []
    for k in sorted(off):
        a, b = off[k], on[k]
        rows.append({
            "shell_lo_km": k * 25, "shell_mid_km": k * 25 + 12.5, "agents": a["agents"],
            "manoeuvrable": a["manoeuvrable"], "clones": a["clones"],
            "close_passes_per_day_off": sum(a["passes"].values()) * per_day,
            "close_passes_per_day_on": sum(b["passes"].values()) * per_day,
            **{f"{p}_per_day_off": a["passes"][p] * per_day for p in PAIR_KEYS},
            **{f"{p}_per_day_on": b["passes"][p] * per_day for p in PAIR_KEYS},
            "close_passes_per_day_off_with_real_altitudes": a["passes_with_altitude"] * per_day,
            "unique_pairs_off": a["unique_pairs"], "manoeuvres_per_day": b["episodes"] * per_day,
            "dv_m_s_per_day": b["dv_m_s"] * per_day,
            "unavoidable_passes_per_day": (b["passes"]["payload_x_nonmanoeuvrable"]
                                           + b["passes"]["nonmanoeuvrable_x_nonmanoeuvrable"]) * per_day,
            "agents_manoeuvred": b["agents_manoeuvred"], "max_offset_km": b["max_offset_km"],
            "wall_s_off": a["wall_s"], "wall_s_on": b["wall_s"]})
    sh = pd.DataFrame(rows)
    simulated = pop[pop.shell.isin(off.keys())]
    tot = lambda m, p: sum(r["passes"][p] for r in res if r["mode"] == m)   # noqa: E731
    ep = sum(r["episodes"] for r in res if r["mode"] == "on")
    dv = sum(r["dv_m_s"] for r in res if r["mode"] == "on")
    unav = tot("on", "payload_x_nonmanoeuvrable") + tot("on", "nonmanoeuvrable_x_nonmanoeuvrable")
    m = {
        "agents": int(len(simulated)), "manoeuvrable_agents": int(simulated.payload.sum()),
        "agents_by_type": {k: int(v) for k, v in simulated.otype.value_counts().items()},
        "synthetic_clones": int(simulated.clone.sum()),
        "shells": int(len(off)), "sim_hours": sim_s / 3600, "dt_s": dt,
        "close_passes_per_day_off": round(sum(tot("off", p) for p in PAIR_KEYS) * per_day, 1),
        "close_passes_per_day_on": round(sum(tot("on", p) for p in PAIR_KEYS) * per_day, 1),
        "close_passes_by_pair_off": {p: round(tot("off", p) * per_day, 1) for p in PAIR_KEYS},
        "close_passes_by_pair_on": {p: round(tot("on", p) * per_day, 1) for p in PAIR_KEYS},
        "manoeuvres_per_day": round(ep * per_day, 1),
        "total_dv_m_s_per_day": round(dv * per_day, 1),
        "mean_dv_per_manoeuvre_m_s": round(dv / ep, 2) if ep else None,
        "unavoidable_passes_per_day": round(unav * per_day, 1),
        "unavoidable_split_per_day": {p: round(tot("on", p) * per_day, 1) for p in PAIR_KEYS[1:]},
        "payload_x_payload_removed_pct": (round(100 * (1 - tot("on", PAIR_KEYS[0]) / tot("off", PAIR_KEYS[0])), 1)
                                          if tot("off", PAIR_KEYS[0]) else None),
        "payload_x_nonmanoeuvrable_removed_pct": (round(100 * (1 - tot("on", PAIR_KEYS[1]) / tot("off", PAIR_KEYS[1])), 1)
                                                  if tot("off", PAIR_KEYS[1]) else None),
        "agents_that_manoeuvred": int(sum(r["agents_manoeuvred"] for r in res if r["mode"] == "on")),
        "unique_close_pairs_off": int(sum(r["unique_pairs"] for r in res if r["mode"] == "off")),
        "close_passes_per_day_off_with_real_altitudes": round(
            sum(r["passes_with_altitude"] for r in res if r["mode"] == "off") * per_day, 1),
        "wall_clock_s": round(wall, 1),
        "cpu_s": round(sum(r["wall_s"] for r in res), 1),
    }
    return m, sh


def calibration(ag: pd.DataFrame, al: pd.DataFrame, today_shells: pd.DataFrame, window_h: float,
                metrics: dict) -> dict:
    """Engine sub-1 km alerts (one row per pair per window) vs the boids baseline in the same shells."""
    shell_of = dict(zip(ag.norad, ag.shell))
    s1, s2 = al.norad_1.map(shell_of), al.norad_2.map(shell_of)
    same = al[(s1 == s2) & s1.notna()]
    per_day = 24.0 / window_h
    sim_shells = set((today_shells.shell_lo_km // 25).astype(int))
    eng_same = int(same.norad_1.map(shell_of).isin(sim_shells).sum())
    lo, hi = today_shells.shell_lo_km.min(), today_shells.shell_lo_km.max() + 25
    eng_band = int(al.alt_km.between(lo, hi).sum())
    sim = metrics["close_passes_per_day_off"]
    return {
        "engine_run_id": RUN_ID, "engine_window_hours": window_h,
        "engine_alerts_lt1km_per_day_all": round(len(al) * per_day, 1),
        "engine_alerts_lt1km_per_day_altitude_band": round(eng_band * per_day, 1),
        "altitude_band_km": [float(lo), float(hi)],
        "engine_alerts_lt1km_per_day_same_shell_agents": round(eng_same * per_day, 1),
        "boids_baseline_close_passes_per_day": sim,
        "ratio_boids_to_engine_same_shell": round(sim / (eng_same * per_day), 2) if eng_same else None,
        "ratio_boids_to_engine_altitude_band": round(sim / (eng_band * per_day), 2) if eng_band else None,
        "boids_unique_pairs_in_sim_window": metrics["unique_close_pairs_off"],
        "diagnostic_boids_baseline_with_real_altitudes_per_day": metrics["close_passes_per_day_off_with_real_altitudes"],
        "diagnostic_ratio_with_real_altitudes_to_engine_same_shell": (
            round(metrics["close_passes_per_day_off_with_real_altitudes"] / (eng_same * per_day), 3) if eng_same else None),
        "note": ("Engine alerts are one row per object pair per 72 h window (closest approach, 3D SGP4); the boids "
                 "baseline counts every pass under 1 km on 2D shells. Flattening a 25 km shell to one sphere "
                 "removes radial separation, which raises the 2D rate; pairs that straddle a shell boundary "
                 "are never compared, which lowers it. Diagnostic: the same 2D passes re-tested with each object's "
                 "real mean altitude put back (miss = hypot(2D miss, altitude difference)); orbital eccentricity is "
                 "still ignored, so this undercounts."),
    }


def engine_per_shell(ag: pd.DataFrame, al: pd.DataFrame, window_h: float) -> dict:
    """Engine sub-1 km alerts per day whose two objects are agents of the same shell, keyed by shell floor (km)."""
    shell_of = dict(zip(ag.norad, ag.shell))
    s1, s2 = al.norad_1.map(shell_of), al.norad_2.map(shell_of)
    same = s1[(s1 == s2) & s1.notna()].astype(int)
    return {int(k) * 25: v * 24.0 / window_h for k, v in same.value_counts().items()}


def chart(summary: dict, path: Path) -> None:
    import matplotlib
    matplotlib.use("Agg")   # file output only
    import matplotlib.pyplot as plt
    INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"
    C_OFF, C_ON = "#9aa5b1", "#257de0"
    sc = [s for s in ("today", "2028_linear", "2028_exponential") if s in summary["scenarios"]]
    lab = {"today": "Today\n(9 Dec 2026)", "2028_linear": "Dec 2028\nlinear", "2028_exponential": "Dec 2028\nexponential"}
    M = summary["scenarios"]
    fig, axes = plt.subplots(1, 3, figsize=(13, 4.4))
    x = np.arange(len(sc))

    def style(ax, title, ylabel):
        ax.set_title(title, fontsize=10, color=INK, loc="left")
        ax.set_ylabel(ylabel, fontsize=9, color=INK2)
        ax.set_xticks(x, [lab[s] for s in sc], fontsize=8.5, color=INK)
        ax.grid(axis="y", color=GRID, lw=0.8); ax.set_axisbelow(True)
        for s in ("top", "right"):
            ax.spines[s].set_visible(False)
        ax.tick_params(colors=INK2, labelsize=8)
        ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))

    def label(ax, xs, ys, fmt="{:,.0f}"):
        for xi, yi in zip(xs, ys):
            ax.text(xi, yi, fmt.format(yi), ha="center", va="bottom", fontsize=8, color=INK)

    ax = axes[0]
    off = [M[s]["close_passes_per_day_off"] for s in sc]
    on = [M[s]["close_passes_per_day_on"] for s in sc]
    ax.bar(x - 0.2, off, 0.38, color=C_OFF, label="Steering off (layer 1 only)")
    ax.bar(x + 0.2, on, 0.38, color=C_ON, label="Steering on (boids)")
    label(ax, x - 0.2, off); label(ax, x + 0.2, on)
    ax.legend(frameon=False, fontsize=8, loc="upper left")
    style(ax, "Close passes under 1 km per day", "passes per day")
    ax = axes[1]
    v = [M[s]["manoeuvres_per_day"] for s in sc]
    ax.bar(x, v, 0.5, color=C_ON); label(ax, x, v)
    style(ax, "Avoidance manoeuvres per day", "manoeuvre episodes per day")
    ax = axes[2]
    v = [M[s]["total_dv_m_s_per_day"] / 1000 for s in sc]
    ax.bar(x, v, 0.5, color=C_ON); label(ax, x, v, "{:,.1f}")
    style(ax, "Steering effort per day, all agents", "kinematic Δv, km/s per day")
    p = summary["parameters"]
    cal = summary.get("calibration") or {}
    fig.suptitle("Boids avoidance layer on 25 km shells: today vs Dec 2028 (behavioural what-if, not flight dynamics)",
                 fontsize=11, color=INK, x=0.01, ha="left")
    fig.text(0.01, 0.01, f"{M[sc[0]]['sim_hours']:.0f} h simulated per scenario, dt {p['dt_s']:.0f} s, horizon "
             f"{p['horizon_s']:.0f} s, d_safe {p['d_safe_km']} km. Payloads steer; debris, rocket bodies and unknowns "
             "do not. Δv is kinematic steering effort, not a burn plan.\n"
             f"Flattening each shell to 2D gives {cal.get('ratio_boids_to_engine_same_shell', float('nan')):.1f}x the "
             "engine's sub-1 km alert rate today (see calibration in boids_summary.json). "
             "Source: U.S. Space Command, via Space-Track.org", fontsize=7.5, color=INK2)
    fig.tight_layout(rect=(0, 0.06, 1, 0.95))
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


# --------------------------------------------------------------------------- #
# Fixture for web/boids.test.js
# --------------------------------------------------------------------------- #
def make_fixture(path: Path, n_steps: int = 200) -> dict:
    """40 agents on two shells with built-in encounters; Python runs it, JS must reproduce it."""
    rng = np.random.default_rng(7)
    prm = dict(B.DEFAULTS)
    pos, vel, rad, shell, steer, group, speed = [], [], [], [], [], [], []

    def add(p, v, R, k, s_, g, spd):
        pos.append(p); vel.append(v); rad.append(R); shell.append(k); steer.append(s_); group.append(g); speed.append(spd)

    def unit(x):
        return x / np.linalg.norm(x)

    for k, alt in ((0, 487.5), (1, 562.5)):
        R = B.RE + alt
        vc = np.sqrt(B.MU / R)
        # 8 encounters: agent A and an intruder that reaches A's position at t_meet with a small lateral miss
        for e in range(8):
            q = unit(rng.normal(size=3)) * R
            east = unit(np.cross([0, 0, 1.0], q))
            north = unit(np.cross(q, east))
            hd = rng.uniform(0, 2 * np.pi)
            tA = np.cos(hd) * east + np.sin(hd) * north
            ang = rng.choice([180.0, 150.0, 90.0, 40.0])        # crossing angle
            miss = rng.choice([0.0, 0.4, 1.5])
            if e == 0:
                ang, miss = 180.0, 0.0                          # exact head-on: exercises the turn-right fallback
            tB = np.cos(np.radians(ang)) * tA + np.sin(np.radians(ang)) * unit(np.cross(q, tA))
            qB = unit(q + unit(np.cross(tA, q)) * miss) * R
            tB = unit(tB - np.dot(tB, qB / R) * qB / R)
            t_meet = rng.uniform(300, 1500)
            sA, sB = vc * (1 + rng.uniform(-2e-3, 2e-3)), vc * (1 + rng.uniform(-2e-3, 2e-3))
            if e == 0:
                sB = sA
            pA, vA = B.rotate(q[None], (tA * sA)[None], np.array([R]), np.array([sA]), -t_meet)
            pB, vB = B.rotate(qB[None], (tB * sB)[None], np.array([R]), np.array([sB]), -t_meet)
            gA = 0 if e % 3 == 0 else -1
            add(pA[0], vA[0], R, k, True, gA, sA)
            add(pB[0], vB[0], R, k, bool(e % 2 == 0), -1, sB)          # odd encounters: intruder is debris
        # a co-moving train of 4 flockmates (group 0), 20 km apart along track, slight heading spread
        q = unit(rng.normal(size=3)) * R
        east = unit(np.cross([0, 0, 1.0], q))
        for m_ in range(4):
            p0, v0 = B.rotate(q[None], (east * vc)[None], np.array([R]), np.array([vc]), m_ * 20.0 / vc)
            nrm = unit(np.cross(p0[0], v0[0]))
            v1 = unit(v0[0] + nrm * rng.uniform(-3e-3, 3e-3)) * vc
            add(p0[0] + nrm * rng.uniform(-1, 1), v1, R, k, True, 0, vc * (1 + 1e-4 * m_))
    pos = np.array(pos); vel = np.array(vel)
    rad, speed = np.array(rad), np.array(speed)
    pos = pos * (rad / np.linalg.norm(pos, axis=1))[:, None]
    inp = {"pos": pos.ravel().tolist(), "vel": vel.ravel().tolist(), "radius": rad.tolist(),
           "speed": speed.tolist(), "shell": shell, "steer": [int(s) for s in steer], "group": group}
    st = B.create_state(pos, vel, rad, shell, steer, group, speed, prm)
    passes, episodes, active_steps, dv_steps = [], 0, 0, []
    for k in range(n_steps):
        o = B.step(st)
        passes += [[int(i), int(j), int(k), float(m)] for i, j, m in zip(o["close_i"], o["close_j"], o["close_miss"])]
        episodes += o["new_manoeuvres"]
        active_steps += o["manoeuvring"]
        dv_steps.append(o["dv_step"])
    # same population with steering off, for the OFF-vs-ON check
    st0 = B.create_state(pos, vel, rad, shell, np.zeros(len(rad), bool), group, speed, prm)
    passes_off = 0
    for k in range(n_steps):
        passes_off += len(B.step(st0)["close_i"])
    fx = {"description": "Fixed boids scenario generated by analysis/boids/run_boids.py --write-fixture; "
                         "web/boids.test.js must reproduce it.",
          "params": prm, "steps": n_steps, "dt_s": prm["dt_s"], "input": inp,
          "expected": {"pos": st.pos.ravel().tolist(), "vel": st.vel.ravel().tolist(),
                       "ref_pos": st.ref_pos.ravel().tolist(), "dv": st.dv.tolist(),
                       "close_passes": passes, "close_pass_count": len(passes), "close_pass_count_off": passes_off,
                       "manoeuvre_episodes": int(episodes), "active_agent_steps": int(active_steps),
                       "dv_total_m_s": float(st.dv.sum())}}
    path.write_text(json.dumps(fx, indent=1), encoding="utf-8")
    return fx


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Boids avoidance layer on 25 km shells: today vs 2028.")
    ap.add_argument("--hours", type=float, default=4.0, help="simulated hours per scenario (default 4)")
    ap.add_argument("--dt", type=float, default=B.DEFAULTS["dt_s"], help="step, s")
    ap.add_argument("--workers", type=int, default=min(12, os.cpu_count() or 1))
    ap.add_argument("--scenarios", default="today,2028_linear,2028_exponential")
    ap.add_argument("--out", type=Path, default=OUT)
    ap.add_argument("--write-fixture", action="store_true", help="only regenerate fixture_small.json")
    a = ap.parse_args(argv)

    if a.write_fixture:
        fx = make_fixture(HERE / "fixture_small.json")
        e = fx["expected"]
        print(f"fixture: {len(fx['input']['radius'])} agents, {fx['steps']} steps, close passes on/off "
              f"{e['close_pass_count']}/{e['close_pass_count_off']}, episodes {e['manoeuvre_episodes']}")
        return 0

    t_all = time.perf_counter()
    prm = {**B.DEFAULTS, "dt_s": a.dt}
    n_steps = int(round(a.hours * 3600 / a.dt))
    sim_s = n_steps * a.dt
    a.out.mkdir(parents=True, exist_ok=True)

    obj, al, t0, window_h = load_snapshot()
    ag, dropped = build_agents(obj, t0, prm)
    print(f"{len(obj):,} screenable objects; {len(ag):,} near-circular agents; dropped {dropped}", flush=True)

    fc = json.loads(FORECAST.read_text(encoding="utf-8"))
    pops = {"today": ag}
    for variant in ("linear", "exponential"):
        f = {g: fc["leo_2028"][g][variant] / fc["leo_today"][g] for g in SCALED_GROUPS}
        pops[f"2028_{variant}"] = scale_population(ag, f, SEED + (variant == "exponential"))
    wanted = [s.strip() for s in a.scenarios.split(",") if s.strip()]

    tasks = [t for s in wanted for t in shell_tasks(pops[s], s, prm, n_steps)]
    tasks.sort(key=lambda t: -t["cost"])          # biggest shells first keeps all workers busy
    print(f"{len(tasks)} shell runs, {n_steps} steps of {a.dt:g} s each, {a.workers} workers", flush=True)
    results, t_sc = {s: [] for s in wanted}, time.perf_counter()
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        for r in ex.map(simulate_shell, tasks):
            results[r["scenario"]].append(r)
    wall_sim = time.perf_counter() - t_sc

    summary = {
        "generated_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "snapshot": "20261209", "engine_run_id": RUN_ID, "window_start_utc": t0.isoformat(),
        "model": "behavioural what-if, boids on 25 km shells",
        "parameters": {**prm, "sim_hours": sim_s / 3600, "steps": n_steps,
                       "warmup_s": int(np.ceil(prm["horizon_s"] / prm["dt_s"])) * prm["dt_s"],
                       "clone_min_spacing_km": CLONE_MIN_KM,
                       "units": "suffix gives the unit; k_* are gains; speeds km/s, accelerations km/s^2"},
        "population": {"screenable_objects": int(len(obj)), "agents_today": int(len(ag)), "dropped": dropped,
                       "agents_alone_in_their_shell_not_simulated": int((ag.groupby("shell").size() < 2).sum()),
                       "flocks": list(FLOCKS),
                       "scale_factors_2028": {v: {g: round(fc["leo_2028"][g][v] / fc["leo_today"][g], 4)
                                                  for g in SCALED_GROUPS} for v in ("linear", "exponential")}},
        "scenarios": {}, "calibration": None, "notes": NOTES,
    }
    for s in wanted:
        cpu = sum(r["wall_s"] for r in results[s])
        # wall clock per scenario: its share of the parallel run (scenarios share one worker pool)
        share = cpu / max(sum(r["wall_s"] for rr in results.values() for r in rr), 1e-9) * wall_sim
        m, sh = aggregate(results[s], pops[s], sim_s, a.dt, share)
        summary["scenarios"][s] = m
        if s == "today":
            summary["calibration"] = calibration(ag, al, sh, window_h, m)
            sh["engine_alerts_lt1km_per_day_same_shell"] = sh.shell_lo_km.map(engine_per_shell(ag, al, window_h)).fillna(0)
        sh.round(3).to_csv(a.out / f"boids_shells_{s}.csv", index=False)
    summary["wall_clock_total_s"] = round(time.perf_counter() - t_all, 1)
    (a.out / "boids_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    chart(summary, a.out / "boids_today_vs_2028.png")
    for s, m in summary["scenarios"].items():
        print(s, json.dumps({k: m[k] for k in ("agents", "manoeuvrable_agents", "shells", "close_passes_per_day_off",
                                                "close_passes_per_day_on", "manoeuvres_per_day",
                                                "total_dv_m_s_per_day", "mean_dv_per_manoeuvre_m_s",
                                                "unavoidable_passes_per_day", "wall_clock_s")}), flush=True)
    print("calibration", json.dumps(summary["calibration"], indent=1))
    print(f"total wall clock {summary['wall_clock_total_s']} s -> {a.out}")
    return 0


NOTES = [
    "Behavioural what-if, not flight dynamics: agents are boids on 2D spherical shells, not orbits.",
    "Layer 1 = each object's real orbital plane (SGP4 state at the window start) as a great circle on the "
    "mid-altitude sphere of its 25 km shell; angular rate = circular rate at the object's own mean altitude, "
    "so |v| differs from sqrt(MU/R) by at most ~0.3% and objects at different real altitudes drift in phase.",
    "Layer 2 = separation (predictive, straight-line relative motion), alignment and cohesion (weak, only between "
    "co-moving flockmates of the same constellation), plus path following back to layer 1. Avoidance has "
    "priority: path following is suspended while separation is active.",
    "Speed is fixed on the shell, so steering only turns the heading; the along-velocity part of the "
    "acceleration is dropped before clamping and is not counted as delta-v. Real satellites cannot steer freely "
    "sideways; a heading change is the costliest manoeuvre in orbital mechanics and real collision avoidance "
    "uses along-track phasing instead, which this model cannot represent. Delta-v here is kinematic steering "
    "effort, not a burn plan.",
    "Shallow crossings (same-inclination shells, relative speeds of 1-4 km/s) are the hardest case for "
    "heading-only steering: the relative velocity is almost cross-track, so turning mostly shifts the time "
    "of closest approach rather than the miss distance.",
    "Every PAYLOAD is treated as manoeuvrable (upper bound: many payloads are dead or have no propulsion); "
    "debris, rocket bodies and unknown objects never steer.",
    "Both payloads of a payload pair react (implicit cooperation). With no lateral offset each turns to its own right.",
    "Flattening a 25 km shell onto one sphere merges sub-shells that never meet in 3D: in today's 450-475 km "
    "shell Starlink sits at about 462.7, 465.5, 470 and 474.5 km, and most 2D passes there are between "
    "sub-shells. Hence the baseline is ~11x the engine's alert rate (calibration); the diagnostic that puts "
    "the real mean altitudes back gives about 0.6x.",
    "2028 clones keep their parent's altitude and plane but take a random phase, ignoring the designed "
    "phasing of a constellation; same-altitude crossings in 2028 are therefore a pessimistic case (see "
    "close_passes_per_day_off_with_real_altitudes).",
    "Only near-circular objects (e < 0.01 or apogee - perigee < 50 km) are agents; objects interact only "
    "within their own 25 km shell, so encounters across a shell boundary are not modelled.",
    "Close pass = straight-line closest approach inside a step with miss < d_alarm; a pair that keeps the "
    "same geometry can pass more than once in the simulated window. Nothing is counted during a warm-up of one "
    "separation horizon; rates are scaled to per day from the counted duration.",
    "Unavoidable passes = steering-on passes that involve at least one non-manoeuvrable object (debris x debris "
    "cannot be steered at all; payload x debris failures are the rest).",
    "mean_dv_per_manoeuvre = all steering delta-v (avoidance + return to track + flocking) / manoeuvre episodes.",
    "All scenarios share one worker pool; a scenario's wall_clock_s is its CPU-time share of the parallel run, "
    "cpu_s is its summed worker time, and wall_clock_total_s is the whole CLI.",
    "2028: groups scaled to the forecast_20261209 Dec 2028 values (linear and exponential) by cloning agents onto "
    "their parent's great circle at a random phase (seed 20261209) or dropping agents at random; UNKNOWN and "
    "analyst objects held flat.",
]


if __name__ == "__main__":
    raise SystemExit(main())
