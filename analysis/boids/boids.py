"""Orbital Sentinel -- boids avoidance layer on 25 km orbital shells.

A BEHAVIOURAL WHAT-IF MODEL, NOT FLIGHT DYNAMICS.  It asks: if every
manoeuvrable satellite followed three local rules (Reynolds' boids, 1987) on
top of its real orbital track, how many close passes would disappear, how often
would satellites have to react, and what would the steering cost?

Two layers
----------
Layer 1, the path.  Every agent has a reference state (p_ref, v_ref) that moves
along a great circle of its shell sphere at constant speed.  The great circle is
the object's real orbital plane (its SGP4 state at the snapshot window start),
the sphere radius is the mid-altitude of its 25 km shell, and the angular rate
is the circular rate at the object's own mean altitude.  Objects that do not
steer simply ride layer 1.

Layer 2, steering, only for manoeuvrable agents.  Three boid rules plus path
following give a tangent-plane acceleration:

  separation(i)  predictive avoidance.  For each neighbour, straight-line
                 relative motion gives the time t* and vector of closest
                 approach within a short horizon; if the predicted miss is
                 under d_safe the agent is pushed away from that vector,
                 harder the deeper and the sooner the intrusion.
  alignment(i)   turn toward the mean heading of co-moving flockmates.
  cohesion(i)    drift toward the centroid of co-moving flockmates.
  path following spring-damper back to (p_ref, v_ref) so the agent rejoins its
                 track once the threat has passed.  Suspended while separation
                 is active (avoidance has priority).

Pseudospherical 2D constraint
-----------------------------
The globe is read as a stack of 2D spherical shells.  Agents interact only
with agents of the same shell, positions stay on the shell sphere, velocities
stay in its tangent plane, and the speed of every agent is fixed.  Steering can
therefore only turn the heading: the acceleration is projected onto the
agent's cross-track ("right") direction before it is clamped and integrated.
A component along the velocity would be undone by the speed renormalisation,
so it is dropped instead of being counted as delta-v.

Integration (per step): heading update v += a_lat * right * dt, renormalise
|v|; then rotate (p, v) about the orbit normal p x v by |v| dt / R (exact
great-circle motion), then re-project p onto the sphere and v onto the tangent
plane.  An agent with zero steering moves exactly like its reference.

Close passes: for every same-shell pair, straight-line relative motion inside
the step (as the screening engine does); a pass is counted when the time of
closest approach falls inside [0, dt) and the miss is under d_alarm.

Assumptions and limits (stated, not hidden)
-------------------------------------------
* Real satellites cannot steer freely sideways.  Turning the velocity is a
  plane change, the most expensive manoeuvre in orbit; real collision
  avoidance uses small along-track (phasing) burns hours ahead, which this
  model cannot represent because the speed is fixed.  The delta-v reported is
  KINEMATIC STEERING EFFORT (integral of |a| dt), not a burn plan and not
  comparable one-to-one with operational manoeuvre budgets.
* Heading-only steering is weakest for shallow crossings (relative speed of a
  few km/s, typical inside one constellation shell): the relative velocity is
  then almost cross-track, so turning mostly shifts the time of closest
  approach rather than the miss distance.
* Flattening a 25 km shell onto one sphere removes the radial separation
  between its objects (e.g. Starlink sub-shells a few km apart), so close
  passes are more frequent than in 3D.  The calibration against the engine's
  alerts measures this.
* Great circles do not precess (no J2), orbits are circular, the horizon is
  short (linear prediction), and every payload is treated as manoeuvrable.
* Both agents of a payload pair react (implicit cooperation); in a head-on
  case with no lateral offset each turns to its own right.

All functions are pure numpy/scipy and importable.  web/boids.js implements the
same step; analysis/boids/fixture_small.json pins the two together.
"""
from __future__ import annotations

import numpy as np
from scipy.spatial import cKDTree

MU = 398600.4418   # km^3/s^2
RE = 6378.137      # km

# Every default is an assumption of the what-if; units are in the key names.
DEFAULTS = {
    "shell_km": 25.0,            # width of an altitude shell (one 2D sphere)
    "ecc_max": 0.01,             # near-circular: eccentricity below this ...
    "dq_max_km": 50.0,           # ... or apogee - perigee below this
    "dt_s": 10.0,                # integration step
    "horizon_s": 120.0,          # separation look-ahead
    "v_rel_max_km_s": 16.0,      # nominal perception radius r_p = v_rel_max * horizon (see candidate_pairs)
    "d_safe_km": 2.0,            # separation reacts to predicted misses under this
    "d_alarm_km": 1.0,           # a close pass is a miss under this
    "tau0_s": 10.0,              # urgency floor: 1 / max(t*, tau0)
    "k_sep_km_s": 0.08,          # separation gain: a = k_sep * urgency
    "r_align_km": 50.0,          # flockmate radius for alignment and cohesion
    "v_flock_km_s": 0.1,         # flockmates must be co-moving: relative speed under this
    "k_align_per_s": 1e-3,       # alignment gain (weak)
    "k_coh_per_s2": 1e-6,        # cohesion gain (weak)
    "k_path_per_s2": 1.0 / 120.0 ** 2,  # path-following spring, 120 s time constant
    "c_path_per_s": 2.0 / 120.0,         # path-following damper (critically damped)
    "a_max_km_s2": 1e-3,         # steering acceleration cap (1 m/s^2)
    "w_min_km_s": 1e-6,          # relative speeds below this are treated as zero
    "m_eps_km": 1e-6,            # miss vectors shorter than this use the turn-right fallback
}


# --------------------------------------------------------------------------- #
# Small vector helpers (explicit component sums so JS reproduces the rounding)
# --------------------------------------------------------------------------- #
def _dot(a, b):
    return a[:, 0] * b[:, 0] + a[:, 1] * b[:, 1] + a[:, 2] * b[:, 2]


def _norm(a):
    return np.sqrt(a[:, 0] * a[:, 0] + a[:, 1] * a[:, 1] + a[:, 2] * a[:, 2])


def _cross(a, b):
    return np.stack([a[:, 1] * b[:, 2] - a[:, 2] * b[:, 1],
                     a[:, 2] * b[:, 0] - a[:, 0] * b[:, 2],
                     a[:, 0] * b[:, 1] - a[:, 1] * b[:, 0]], axis=1)


def _scatter(n, idx, vals):
    """Sum rows of vals (k, 3) into an (n, 3) array at idx."""
    out = np.zeros((n, 3))
    if len(idx):
        for c in range(3):
            out[:, c] = np.bincount(idx, weights=vals[:, c], minlength=n)
    return out


# --------------------------------------------------------------------------- #
# Shell geometry
# --------------------------------------------------------------------------- #
def circular_speed(radius):
    return np.sqrt(MU / radius)


def to_shell(r, v, radius, speed):
    """Project a real state onto the shell: p on the sphere, v tangent with |v| = speed."""
    rn = _norm(r)
    p = r * (radius / rn)[:, None]
    ph = p / radius[:, None]
    vt = v - _dot(v, ph)[:, None] * ph     # drop the radial velocity
    vt = vt * (speed / _norm(vt))[:, None]
    return p, vt


def right_dir(p, v):
    """Unit cross-track direction to the agent's right (forward x up)."""
    b = _cross(v, p)
    return b / _norm(b)[:, None]


def renormalise(v, speed):
    return v * (speed / _norm(v))[:, None]


def rotate(p, v, radius, speed, dt):
    """Exact great-circle motion by angle |v| dt / R, then re-project (numerical hygiene).

    p, v must be tangent with |v| = speed.  Rodrigues about n = p x v reduces
    to a planar rotation because p and v are perpendicular.
    """
    th = speed * dt / radius
    c, s = np.cos(th), np.sin(th)
    p2 = p * c[:, None] + v * (radius / speed * s)[:, None]
    v2 = v * c[:, None] - p * (speed / radius * s)[:, None]
    p2 = p2 * (radius / _norm(p2))[:, None]
    ph = p2 / radius[:, None]
    v2 = v2 - _dot(v2, ph)[:, None] * ph
    v2 = v2 * (speed / _norm(v2))[:, None]
    return p2, v2


# --------------------------------------------------------------------------- #
# Neighbour search
# --------------------------------------------------------------------------- #
def search_radius(speed_max, horizon, pad):
    return speed_max * horizon + pad


def candidate_pairs(pos, vel, shell, horizon, radius_km):
    """Same-shell pairs (i < j) whose mid-horizon points are within radius_km.

    With radius_km = search_radius(|v|max, horizon, pad) this returns every pair
    that can come within `pad` km in [0, horizon].  It plays the role of the
    perception radius r_p = v_rel_max * horizon on positions, but is searched
    on the mid-horizon points c = p + v * horizon / 2: each agent stays within
    |v| horizon / 2 of its own c, so two agents whose c are farther apart than
    |v|max * horizon + pad cannot get closer than pad.  Exact for straight-line
    prediction, and about 4x fewer pairs than a search on positions with r_p.
    """
    c = pos + vel * (0.5 * horizon)
    pairs = cKDTree(c).query_pairs(radius_km, output_type="ndarray")
    if len(pairs) == 0:
        return np.zeros(0, np.int64), np.zeros(0, np.int64)
    i, j = pairs[:, 0].astype(np.int64), pairs[:, 1].astype(np.int64)
    same = shell[i] == shell[j]
    return i[same], j[same]


# --------------------------------------------------------------------------- #
# The three boid rules and path following (pure functions over pair lists)
#
# Pair arrays: i < j index agents, d = p_j - p_i and w = v_j - v_i (km, km/s).
# --------------------------------------------------------------------------- #
def separation(d, w, i, j, right, steer, prm):
    """Predictive avoidance.  Returns (acceleration (n, 3), active mask (n,))."""
    n = len(right)
    acc, active = np.zeros((n, 3)), np.zeros(n, bool)
    sel = steer[i] | steer[j]
    i, j, d, w = i[sel], j[sel], d[sel], w[sel]
    dw, ww = _dot(d, w), _dot(w, w)
    ok = (dw < 0) & (ww > prm["w_min_km_s"] ** 2)          # only pairs still closing in
    i, j, d, w, dw, ww = i[ok], j[ok], d[ok], w[ok], dw[ok], ww[ok]
    t = np.minimum(-dw / ww, prm["horizon_s"])              # t* in (0, horizon]
    mv = d + w * t[:, None]                                 # j relative to i at closest approach
    m = _norm(mv)
    hit = m < prm["d_safe_km"]
    i, j, t, mv, m = i[hit], j[hit], t[hit], mv[hit], m[hit]
    if len(i) == 0:
        return acc, active
    urgency = (prm["d_safe_km"] - m) / prm["d_safe_km"] / np.maximum(t, prm["tau0_s"])
    mag = prm["k_sep_km_s"] * urgency
    tiny = m < prm["m_eps_km"]
    mhat = mv / np.where(tiny, 1.0, m)[:, None]
    # dead-on collision course: no miss direction, so each agent turns to its own right
    di = np.where(tiny[:, None], right[i], -mhat)
    dj = np.where(tiny[:, None], right[j], mhat)
    si, sj = steer[i], steer[j]
    acc = _scatter(n, i[si], di[si] * mag[si, None]) + _scatter(n, j[sj], dj[sj] * mag[sj, None])
    active[i[si]] = True
    active[j[sj]] = True
    return acc, active


def flockmates(d, w, i, j, group, prm):
    """Same-group, co-moving neighbours within r_align: the pairs alignment and cohesion use."""
    same = (group[i] >= 0) & (group[i] == group[j])
    near = same & (_dot(d, d) < prm["r_align_km"] ** 2) & (_dot(w, w) < prm["v_flock_km_s"] ** 2)
    return i[near], j[near]


def alignment(vel, speed, fi, fj, steer, prm):
    """Turn toward the mean heading of flockmates (weak)."""
    n = len(vel)
    acc = np.zeros((n, 3))
    if len(fi) == 0:
        return acc
    vh = vel / speed[:, None]
    s = _scatter(n, fi, vh[fj]) + _scatter(n, fj, vh[fi])
    cnt = np.bincount(np.concatenate([fi, fj]), minlength=n)
    k = (cnt > 0) & steer
    if k.any():
        desired = s[k] * (speed[k] / _norm(s[k]))[:, None]
        acc[k] = prm["k_align_per_s"] * (desired - vel[k])
    return acc


def cohesion(pos, fi, fj, steer, prm):
    """Drift toward the centroid of flockmates (weak)."""
    n = len(pos)
    acc = np.zeros((n, 3))
    if len(fi) == 0:
        return acc
    s = _scatter(n, fi, pos[fj]) + _scatter(n, fj, pos[fi])
    cnt = np.bincount(np.concatenate([fi, fj]), minlength=n)
    k = (cnt > 0) & steer
    if k.any():
        acc[k] = prm["k_coh_per_s2"] * (s[k] / cnt[k, None] - pos[k])
    return acc


def path_following(pos, vel, ref_pos, ref_vel, prm):
    """Spring-damper back to the layer-1 reference."""
    return prm["k_path_per_s2"] * (ref_pos - pos) + prm["c_path_per_s"] * (ref_vel - vel)


def close_passes(pos, vel, i, j, dt, prm):
    """Straight-line closest approach inside [0, dt); returns (i, j, miss km, t s) under d_alarm."""
    d, w = pos[j] - pos[i], vel[j] - vel[i]
    dw, ww = _dot(d, w), _dot(w, w)
    ok = ww > prm["w_min_km_s"] ** 2
    t = np.where(ok, -dw / np.where(ok, ww, 1.0), -1.0)
    inside = ok & (t >= 0) & (t < dt)          # the minimum falls in this step: counted exactly once
    m = _norm(d + w * t[:, None])
    hit = inside & (m < prm["d_alarm_km"])
    return i[hit], j[hit], m[hit], t[hit]


# --------------------------------------------------------------------------- #
# State and step
# --------------------------------------------------------------------------- #
class State:
    """Agents of one or more shells.  Arrays are (n, 3) or (n,)."""

    def __init__(self, pos, vel, radius, shell, steer, group, speed=None, params=None):
        self.prm = {**DEFAULTS, **(params or {})}
        self.radius = np.asarray(radius, float)
        self.speed = circular_speed(self.radius) if speed is None else np.asarray(speed, float)
        p = np.array(pos, float).reshape(-1, 3)
        v = np.array(vel, float).reshape(-1, 3)
        # put p on its sphere and v in the tangent plane with |v| = speed
        p = p * (self.radius / _norm(p))[:, None]
        h = p / self.radius[:, None]
        v = v - _dot(v, h)[:, None] * h
        self.pos, self.vel = p, renormalise(v, self.speed)
        self.ref_pos, self.ref_vel = self.pos.copy(), self.vel.copy()
        self.shell = np.asarray(shell, np.int64)
        self.steer = np.asarray(steer, bool)
        self.group = np.asarray(group, np.int64)
        self.n = len(self.pos)
        self.dv = np.zeros(self.n)              # cumulative steering, m/s
        self.active = np.zeros(self.n, bool)    # separation term non-zero this step
        self.t = 0.0

    def offset(self):
        """Steered minus reference position (km), for drawing both."""
        return self.pos - self.ref_pos


def create_state(pos, vel, radius, shell, steer, group, speed=None, params=None):
    return State(pos, vel, radius, shell, steer, group, speed, params)


def step(st: State, dt: float | None = None) -> dict:
    """Advance every agent by dt seconds (default params dt_s).

    Returns close passes of this step (close_i, close_j, close_miss km, close_t s into the step),
    manoeuvring (agents whose separation term is non-zero), new_manoeuvres (of those, how many
    were not active last step: episode starts), dv_step (steering spent this step, m/s) and pairs
    (candidate pairs examined).
    """
    prm = st.prm
    dt = prm["dt_s"] if dt is None else dt
    any_steer = bool(st.steer.any())
    # search horizon: the separation look-ahead when anyone steers, otherwise just this step
    if any_steer:
        hz = prm["horizon_s"]
        r = max(search_radius(st.speed.max(), hz, prm["d_safe_km"]),
                prm["r_align_km"] + prm["v_flock_km_s"] * hz / 2)
    else:
        hz = dt
        r = search_radius(st.speed.max(), hz, prm["d_alarm_km"])
    i, j = candidate_pairs(st.pos, st.vel, st.shell, hz, r * (1 + 1e-9) + 1e-3)
    d, w = st.pos[j] - st.pos[i], st.vel[j] - st.vel[i]

    was_active = st.active
    a_lat = np.zeros(st.n)
    vel = st.vel
    if any_steer:
        right = right_dir(st.pos, st.vel)
        a_sep, active = separation(d, w, i, j, right, st.steer, prm)
        fi, fj = flockmates(d, w, i, j, st.group, prm)
        acc = a_sep + alignment(st.vel, st.speed, fi, fj, st.steer, prm) + cohesion(st.pos, fi, fj, st.steer, prm)
        track = st.steer & ~active        # avoidance has priority over track keeping
        acc[track] += path_following(st.pos[track], st.vel[track], st.ref_pos[track], st.ref_vel[track], prm)
        a_lat = np.clip(_dot(acc, right), -prm["a_max_km_s2"], prm["a_max_km_s2"])
        a_lat[~st.steer] = 0.0
        moved = a_lat != 0
        vel = vel.copy()
        vel[moved] = renormalise(vel[moved] + right[moved] * (a_lat[moved] * dt)[:, None], st.speed[moved])
        st.active = active
    # only pairs that can meet within this step: |d(0)| <= d_alarm + (|v_i| + |v_j|) dt
    reach = prm["d_alarm_km"] + 2 * st.speed.max() * dt + 1e-3
    near = _dot(d, d) < reach * reach
    ci, cj, cm, ct = close_passes(st.pos, vel, i[near], j[near], dt, prm)

    st.pos, st.vel = rotate(st.pos, vel, st.radius, st.speed, dt)
    st.ref_pos, st.ref_vel = rotate(st.ref_pos, st.ref_vel, st.radius, st.speed, dt)
    dv = np.abs(a_lat) * dt * 1000.0
    st.dv += dv
    st.t += dt
    return {"close_i": ci, "close_j": cj, "close_miss": cm, "close_t": ct,
            "manoeuvring": int(st.active.sum()),
            "new_manoeuvres": int((st.active & ~was_active).sum()),
            "dv_step": float(dv.sum()), "pairs": len(i)}
