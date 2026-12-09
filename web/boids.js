/* Boids avoidance layer on 2D orbital shells: a behavioural what-if model,
 * not flight dynamics.  Same rules and same step as analysis/boids/boids.py;
 * analysis/boids/fixture_small.json pins the two implementations together.
 *
 * Model: every 25 km altitude shell is read as one sphere.  Layer 1 is the
 * path: each agent has a reference state (refPos, refVel) that moves along a
 * great circle of its shell at constant speed (its real orbital plane).
 * Layer 2 is steering, only for manoeuvrable agents (steer = 1):
 *   separation  predictive avoidance: straight-line relative motion gives the
 *               time t* (clamped to the horizon) and vector of closest
 *               approach; a predicted miss under d_safe pushes the agent away
 *               from that vector with urgency (d_safe - m) / d_safe / max(t*, tau0).
 *   alignment   turn toward the mean heading of co-moving flockmates (weak).
 *   cohesion    drift toward the centroid of co-moving flockmates (weak).
 *   path following  spring-damper back to the reference; suspended while
 *               separation is active (avoidance has priority).
 * Agents interact only within their shell.  Speed is fixed, so steering can
 * only turn the heading: the acceleration is projected onto the agent's
 * cross-track ("right") direction and clamped to a_max.  Integration: turn the
 * heading, then rotate (p, v) exactly along the great circle by |v| dt / R,
 * then re-project onto the sphere.
 *
 * Real satellites cannot steer freely sideways; the delta-v reported here is
 * kinematic steering effort (sum of |a| dt), not a burn plan.
 *
 * Neighbour search: a uniform spatial hash grid on the mid-horizon points
 * c = p + v * horizon / 2 (each agent stays within |v| horizon / 2 of its c,
 * so the grid finds every pair that can come within d_safe in the horizon).
 *
 * Works in the browser (window.Boids) and in Node (module.exports).
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.Boids = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const MU = 398600.4418; // km^3/s^2
  const RE = 6378.137; // km

  // Same keys and values as DEFAULTS in analysis/boids/boids.py (units in the key names).
  const DEFAULTS = Object.freeze({
    shell_km: 25.0,
    ecc_max: 0.01,
    dq_max_km: 50.0,
    dt_s: 10.0,
    horizon_s: 120.0,
    v_rel_max_km_s: 16.0,
    d_safe_km: 2.0,
    d_alarm_km: 1.0,
    tau0_s: 10.0,
    k_sep_km_s: 0.08,
    r_align_km: 50.0,
    v_flock_km_s: 0.1,
    k_align_per_s: 1e-3,
    k_coh_per_s2: 1e-6,
    k_path_per_s2: 1.0 / 120.0 ** 2,
    c_path_per_s: 2.0 / 120.0,
    a_max_km_s2: 1e-3,
    w_min_km_s: 1e-6,
    m_eps_km: 1e-6,
  });

  // ---------------------------------------------------------------- //
  // State
  // ---------------------------------------------------------------- //
  /**
   * @param {object} input
   *   pos    Float64Array(3n) km, vel Float64Array(3n) km/s
   *   radius Float64Array(n) shell radius per agent, km
   *   shell  Int32Array(n) shell id (agents interact only within a shell)
   *   steer  Uint8Array(n) 1 = manoeuvrable
   *   group  Int32Array(n) flock id, -1 = none
   *   speed  Float64Array(n) optional, km/s (default circular speed sqrt(MU / radius))
   * @param {object} [params] overrides of DEFAULTS
   */
  function createState(input, params) {
    const prm = Object.assign({}, DEFAULTS, params || {});
    const n = input.radius.length;
    const pos = Float64Array.from(input.pos), vel = Float64Array.from(input.vel);
    const radius = Float64Array.from(input.radius);
    const speed = input.speed ? Float64Array.from(input.speed) : radius.map((r) => Math.sqrt(MU / r));
    const shell = input.shell ? Int32Array.from(input.shell) : new Int32Array(n);
    const steer = input.steer ? Uint8Array.from(input.steer) : new Uint8Array(n);
    const group = input.group ? Int32Array.from(input.group) : new Int32Array(n).fill(-1);
    // put p on its sphere and v in the tangent plane with |v| = speed
    for (let i = 0; i < n; i++) {
      const q = 3 * i, R = radius[i];
      let x = pos[q], y = pos[q + 1], z = pos[q + 2];
      const f = R / Math.sqrt(x * x + y * y + z * z);
      x *= f; y *= f; z *= f;
      pos[q] = x; pos[q + 1] = y; pos[q + 2] = z;
      const hx = x / R, hy = y / R, hz = z / R;
      const vr = vel[q] * hx + vel[q + 1] * hy + vel[q + 2] * hz;
      let vx = vel[q] - vr * hx, vy = vel[q + 1] - vr * hy, vz = vel[q + 2] - vr * hz;
      const g = speed[i] / Math.sqrt(vx * vx + vy * vy + vz * vz);
      vel[q] = vx * g; vel[q + 1] = vy * g; vel[q + 2] = vz * g;
    }
    const st = {
      n, params: prm, pos, vel, refPos: pos.slice(), refVel: vel.slice(), radius, speed, shell, steer, group,
      dv: new Float64Array(n), // cumulative steering per agent, m/s
      active: new Uint8Array(n), // 1 if the separation term is non-zero this step
      t: 0,
      // scratch buffers, reused every step
      _c: new Float64Array(3 * n), _acc: new Float64Array(3 * n), _accJ: new Float64Array(3 * n),
      _right: new Float64Array(3 * n), _alat: new Float64Array(n), _nv: new Float64Array(3 * n),
      _fv: new Float64Array(3 * n), _fp: new Float64Array(3 * n), _fn: new Int32Array(n),
      _pi: new Int32Array(1024), _pj: new Int32Array(1024), _order: new Int32Array(n), _key: new Float64Array(n),
    };
    /** Steered minus reference position of agent i (km). */
    st.offset = (i) => [pos[3 * i] - st.refPos[3 * i], pos[3 * i + 1] - st.refPos[3 * i + 1], pos[3 * i + 2] - st.refPos[3 * i + 2]];
    /** All offsets, Float64Array(3n) (km). */
    st.offsetArray = (out) => {
      out = out || new Float64Array(3 * n);
      for (let k = 0; k < 3 * n; k++) out[k] = pos[k] - st.refPos[k];
      return out;
    };
    return st;
  }

  // ---------------------------------------------------------------- //
  // Neighbour search: uniform spatial hash grid, cell = search radius
  // ---------------------------------------------------------------- //
  const OFF = 1024, M = 2048;
  function cellKey(ix, iy, iz) { return ((ix + OFF) * M + (iy + OFF)) * M + (iz + OFF); }

  /** Same-shell pairs (i < j) whose points c are within r; fills st._pi/_pj, returns the count. */
  function candidatePairs(st, c, r) {
    const n = st.n, key = st._key, order = st._order, shell = st.shell;
    const cell = new Int32Array(3 * n);
    for (let i = 0; i < n; i++) {
      const ix = Math.floor(c[3 * i] / r), iy = Math.floor(c[3 * i + 1] / r), iz = Math.floor(c[3 * i + 2] / r);
      cell[3 * i] = ix; cell[3 * i + 1] = iy; cell[3 * i + 2] = iz;
      key[i] = cellKey(ix, iy, iz);
      order[i] = i;
    }
    order.sort((a, b) => key[a] - key[b]);
    const buckets = new Map(); // cell key -> [start, end) in order
    for (let s = 0; s < n; ) {
      let e = s + 1;
      while (e < n && key[order[e]] === key[order[s]]) e++;
      buckets.set(key[order[s]], [s, e]);
      s = e;
    }
    const r2 = r * r, seen = new Float64Array(27);
    let np = 0;
    for (let i = 0; i < n; i++) {
      const cx = c[3 * i], cy = c[3 * i + 1], cz = c[3 * i + 2];
      let ns = 0;
      for (let dx = -1; dx <= 1; dx++) for (let dy = -1; dy <= 1; dy++) for (let dz = -1; dz <= 1; dz++) {
        const k = cellKey(cell[3 * i] + dx, cell[3 * i + 1] + dy, cell[3 * i + 2] + dz);
        let dup = false;
        for (let u = 0; u < ns; u++) if (seen[u] === k) { dup = true; break; }
        if (dup) continue;
        seen[ns++] = k;
        const b = buckets.get(k);
        if (!b) continue;
        for (let s = b[0]; s < b[1]; s++) {
          const j = order[s];
          if (j <= i || shell[j] !== shell[i]) continue;
          const ex = c[3 * j] - cx, ey = c[3 * j + 1] - cy, ez = c[3 * j + 2] - cz;
          if (ex * ex + ey * ey + ez * ez > r2) continue;
          if (np === st._pi.length) {
            const pi = new Int32Array(2 * np), pj = new Int32Array(2 * np);
            pi.set(st._pi); pj.set(st._pj);
            st._pi = pi; st._pj = pj;
          }
          st._pi[np] = i; st._pj[np] = j; np++;
        }
      }
    }
    return np;
  }

  // ---------------------------------------------------------------- //
  // Geometry helpers
  // ---------------------------------------------------------------- //
  /** Exact great-circle motion of (p, v) at index q by angle s dt / R, then re-projection. */
  function rotateAt(P, V, q, R, s, dt) {
    const th = (s * dt) / R, c = Math.cos(th), sn = Math.sin(th);
    const a = (R / s) * sn, b = (s / R) * sn;
    const px = P[q], py = P[q + 1], pz = P[q + 2], vx = V[q], vy = V[q + 1], vz = V[q + 2];
    let x = px * c + vx * a, y = py * c + vy * a, z = pz * c + vz * a;
    let ux = vx * c - px * b, uy = vy * c - py * b, uz = vz * c - pz * b;
    const f = R / Math.sqrt(x * x + y * y + z * z);
    x *= f; y *= f; z *= f;
    const hx = x / R, hy = y / R, hz = z / R;
    const vr = ux * hx + uy * hy + uz * hz;
    ux -= vr * hx; uy -= vr * hy; uz -= vr * hz;
    const g = s / Math.sqrt(ux * ux + uy * uy + uz * uz);
    P[q] = x; P[q + 1] = y; P[q + 2] = z;
    V[q] = ux * g; V[q + 1] = uy * g; V[q + 2] = uz * g;
  }

  // ---------------------------------------------------------------- //
  // Step
  // ---------------------------------------------------------------- //
  /**
   * Advance every agent by dt seconds.
   * @returns {{closePasses: {i,j,miss,t}[], manoeuvring: number, newManoeuvres: number, dvStep: number, pairs: number}}
   *   closePasses: straight-line closest approaches inside [0, dt) under d_alarm (miss km, t s into the step);
   *   manoeuvring: agents whose separation term is non-zero; newManoeuvres: of those, how many were not
   *   active last step (episode starts); dvStep: steering spent this step by all agents, m/s.
   */
  function step(st, dt) {
    const prm = st.params;
    if (dt == null) dt = prm.dt_s;
    const n = st.n, P = st.pos, V = st.vel, RP = st.refPos, RV = st.refVel;
    const radius = st.radius, speed = st.speed, steer = st.steer, group = st.group;
    let anySteer = false, smax = 0;
    for (let i = 0; i < n; i++) { if (steer[i]) anySteer = true; if (speed[i] > smax) smax = speed[i]; }
    // search horizon: the separation look-ahead when anyone steers, otherwise just this step
    let hz, r;
    if (anySteer) {
      hz = prm.horizon_s;
      r = Math.max(smax * hz + prm.d_safe_km, prm.r_align_km + (prm.v_flock_km_s * hz) / 2);
    } else {
      hz = dt;
      r = smax * hz + prm.d_alarm_km;
    }
    r = r * (1 + 1e-9) + 1e-3;
    const C = st._c;
    for (let k = 0; k < 3 * n; k++) C[k] = P[k] + V[k] * (0.5 * hz);
    const np = n > 1 ? candidatePairs(st, C, r) : 0;
    const PI = st._pi, PJ = st._pj;

    const wasActive = st.active.slice();
    const alat = st._alat.fill(0);
    const NV = st._nv; NV.set(V); // velocity flown during this step
    const active = st.active.fill(0);
    if (anySteer) {
      const right = st._right, acc = st._acc.fill(0), accJ = st._accJ.fill(0);
      for (let i = 0; i < n; i++) {
        const q = 3 * i;
        // right = v x p, normalised (forward x up)
        const bx = V[q + 1] * P[q + 2] - V[q + 2] * P[q + 1];
        const by = V[q + 2] * P[q] - V[q] * P[q + 2];
        const bz = V[q] * P[q + 1] - V[q + 1] * P[q];
        const bn = Math.sqrt(bx * bx + by * by + bz * bz);
        right[q] = bx / bn; right[q + 1] = by / bn; right[q + 2] = bz / bn;
      }
      const H = prm.horizon_s, dSafe = prm.d_safe_km, wMin2 = prm.w_min_km_s ** 2;
      const ra2 = prm.r_align_km ** 2, vf2 = prm.v_flock_km_s ** 2;
      const fv = st._fv.fill(0), fp = st._fp.fill(0), fn = st._fn.fill(0);
      for (let k = 0; k < np; k++) {
        const i = PI[k], j = PJ[k], qi = 3 * i, qj = 3 * j;
        const dx = P[qj] - P[qi], dy = P[qj + 1] - P[qi + 1], dz = P[qj + 2] - P[qi + 2];
        const wx = V[qj] - V[qi], wy = V[qj + 1] - V[qi + 1], wz = V[qj + 2] - V[qi + 2];
        const ww = wx * wx + wy * wy + wz * wz;
        // flockmates: same group, within r_align, co-moving
        if (group[i] >= 0 && group[i] === group[j] && dx * dx + dy * dy + dz * dz < ra2 && ww < vf2) {
          const si = speed[i], sj = speed[j];
          fv[qi] += V[qj] / sj; fv[qi + 1] += V[qj + 1] / sj; fv[qi + 2] += V[qj + 2] / sj;
          fv[qj] += V[qi] / si; fv[qj + 1] += V[qi + 1] / si; fv[qj + 2] += V[qi + 2] / si;
          fp[qi] += P[qj]; fp[qi + 1] += P[qj + 1]; fp[qi + 2] += P[qj + 2];
          fp[qj] += P[qi]; fp[qj + 1] += P[qi + 1]; fp[qj + 2] += P[qi + 2];
          fn[i]++; fn[j]++;
        }
        // separation: only pairs still closing in, with a steering agent
        if (!(steer[i] || steer[j])) continue;
        const dw = dx * wx + dy * wy + dz * wz;
        if (!(dw < 0 && ww > wMin2)) continue;
        const t = Math.min(-dw / ww, H);
        const mx = dx + wx * t, my = dy + wy * t, mz = dz + wz * t;
        const m = Math.sqrt(mx * mx + my * my + mz * mz);
        if (!(m < dSafe)) continue;
        const mag = prm.k_sep_km_s * ((dSafe - m) / dSafe / Math.max(t, prm.tau0_s));
        const tiny = m < prm.m_eps_km;
        if (steer[i]) {
          // dead-on collision course: no miss direction, each agent turns to its own right
          if (tiny) { acc[qi] += right[qi] * mag; acc[qi + 1] += right[qi + 1] * mag; acc[qi + 2] += right[qi + 2] * mag; }
          else { acc[qi] += -(mx / m) * mag; acc[qi + 1] += -(my / m) * mag; acc[qi + 2] += -(mz / m) * mag; }
          active[i] = 1;
        }
        if (steer[j]) {
          if (tiny) { accJ[qj] += right[qj] * mag; accJ[qj + 1] += right[qj + 1] * mag; accJ[qj + 2] += right[qj + 2] * mag; }
          else { accJ[qj] += (mx / m) * mag; accJ[qj + 1] += (my / m) * mag; accJ[qj + 2] += (mz / m) * mag; }
          active[j] = 1;
        }
      }
      const kA = prm.k_align_per_s, kC = prm.k_coh_per_s2, kP = prm.k_path_per_s2, cP = prm.c_path_per_s;
      const aMax = prm.a_max_km_s2;
      for (let i = 0; i < n; i++) {
        if (!steer[i]) continue;
        const q = 3 * i;
        let ax = acc[q] + accJ[q], ay = acc[q + 1] + accJ[q + 1], az = acc[q + 2] + accJ[q + 2];
        if (fn[i] > 0) {
          // alignment toward the mean flockmate heading, at this agent's speed
          const s = speed[i], sx = fv[q], sy = fv[q + 1], sz = fv[q + 2];
          const g = s / Math.sqrt(sx * sx + sy * sy + sz * sz);
          ax += kA * (sx * g - V[q]); ay += kA * (sy * g - V[q + 1]); az += kA * (sz * g - V[q + 2]);
          // cohesion toward the flockmate centroid
          ax += kC * (fp[q] / fn[i] - P[q]); ay += kC * (fp[q + 1] / fn[i] - P[q + 1]); az += kC * (fp[q + 2] / fn[i] - P[q + 2]);
        }
        if (!active[i]) {
          // path following; avoidance has priority
          ax += kP * (RP[q] - P[q]) + cP * (RV[q] - V[q]);
          ay += kP * (RP[q + 1] - P[q + 1]) + cP * (RV[q + 1] - V[q + 1]);
          az += kP * (RP[q + 2] - P[q + 2]) + cP * (RV[q + 2] - V[q + 2]);
        }
        // heading-only steering: keep the cross-track component, clamp
        let a = ax * right[q] + ay * right[q + 1] + az * right[q + 2];
        a = Math.min(Math.max(a, -aMax), aMax);
        alat[i] = a;
        if (a !== 0) {
          const f = a * dt;
          let x = V[q] + right[q] * f, y = V[q + 1] + right[q + 1] * f, z = V[q + 2] + right[q + 2] * f;
          const g = speed[i] / Math.sqrt(x * x + y * y + z * z);
          NV[q] = x * g; NV[q + 1] = y * g; NV[q + 2] = z * g;
        }
      }
    }

    // close passes: only pairs that can meet within this step, |d(0)| <= d_alarm + 2 |v|max dt
    const closePasses = [];
    const reach = prm.d_alarm_km + 2 * smax * dt + 1e-3, reach2 = reach * reach;
    const wMin2 = prm.w_min_km_s ** 2, dAlarm = prm.d_alarm_km;
    for (let k = 0; k < np; k++) {
      const i = PI[k], j = PJ[k], qi = 3 * i, qj = 3 * j;
      const dx = P[qj] - P[qi], dy = P[qj + 1] - P[qi + 1], dz = P[qj + 2] - P[qi + 2];
      if (!(dx * dx + dy * dy + dz * dz < reach2)) continue;
      const wx = NV[qj] - NV[qi], wy = NV[qj + 1] - NV[qi + 1], wz = NV[qj + 2] - NV[qi + 2];
      const ww = wx * wx + wy * wy + wz * wz;
      if (!(ww > wMin2)) continue;
      const t = -(dx * wx + dy * wy + dz * wz) / ww;
      if (!(t >= 0 && t < dt)) continue; // the minimum falls in this step: counted exactly once
      const mx = dx + wx * t, my = dy + wy * t, mz = dz + wz * t;
      const m = Math.sqrt(mx * mx + my * my + mz * mz);
      if (m < dAlarm) closePasses.push({ i, j, miss: m, t });
    }

    // move: steered state with the new heading, reference along layer 1
    V.set(NV);
    let dvStep = 0, manoeuvring = 0, newManoeuvres = 0;
    for (let i = 0; i < n; i++) {
      const q = 3 * i;
      rotateAt(P, V, q, radius[i], speed[i], dt);
      rotateAt(RP, RV, q, radius[i], speed[i], dt);
      const d = Math.abs(alat[i]) * dt * 1000.0;
      st.dv[i] += d;
      dvStep += d;
      if (active[i]) { manoeuvring++; if (!wasActive[i]) newManoeuvres++; }
    }
    st.t += dt;
    return { closePasses, manoeuvring, newManoeuvres, dvStep, pairs: np };
  }

  return { DEFAULTS, MU, RE, createState, step, candidatePairs };
});
