/* Collision-avoidance maneuver planner for one conjunction.
 *
 * Model: one impulsive burn on the maneuvering object, `lead` before TCA,
 * along one of the six RTN axes (prograde/retrograde, radial out/in,
 * orbit-normal +/-).
 *
 * How the post-burn path is computed: take the object's SGP4 state at the
 * burn, add the delta-v, and integrate both the burned and the unburned state
 * with the same force model (two-body + J2, RK4, 5 s steps). The difference
 * between the two is the displacement the burn causes; it is added to the
 * SGP4 track. Force-model error is common to both integrations and largely
 * cancels, so the result stays consistent with the SGP4 positions the engine
 * screened. The other object is untouched.
 *
 * The planner: for each lead time and each of the six directions, find the
 * smallest delta-v that lifts the miss distance to the target, and keep the
 * cheapest. The search uses the burn's linear response (displacement per
 * m/s), then every recommendation is checked with a full nonlinear
 * integration, and the delta-v is raised if that check falls short.
 *
 * What it does not do: it does not screen the new trajectory against the rest
 * of the catalog, model covariance or probability of collision, or account
 * for finite burn duration and thruster pointing error.
 *
 * Works in the browser (window.Avoidance) and in Node (module.exports).
 */
(function (root, factory) {
  if (typeof module === "object" && module.exports) module.exports = factory();
  else root.Avoidance = factory();
})(typeof self !== "undefined" ? self : this, function () {
  "use strict";

  const MU = 398600.4418; // km^3/s^2
  const RE = 6378.137; // km
  const J2 = 1.08262668e-3;
  const H = 5; // integration and sampling step, s

  const DIRECTIONS = [
    { key: "prograde", label: "Prograde", axis: "T", sign: 1 },
    { key: "retrograde", label: "Retrograde", axis: "T", sign: -1 },
    { key: "radial-out", label: "Radial out", axis: "R", sign: 1 },
    { key: "radial-in", label: "Radial in", axis: "R", sign: -1 },
    { key: "normal-plus", label: "Normal +", axis: "N", sign: 1 },
    { key: "normal-minus", label: "Normal −", axis: "N", sign: -1 },
  ];

  // ---------------------------------------------------------------- //
  // Dynamics
  // ---------------------------------------------------------------- //
  function deriv(s, out) {
    const x = s[0], y = s[1], z = s[2];
    const r2 = x * x + y * y + z * z, r = Math.sqrt(r2), r3 = r2 * r;
    const k = (1.5 * J2 * MU * RE * RE) / (r2 * r3);
    const zz = (5 * z * z) / r2;
    out[0] = s[3]; out[1] = s[4]; out[2] = s[5];
    out[3] = (-MU * x) / r3 + k * x * (zz - 1);
    out[4] = (-MU * y) / r3 + k * y * (zz - 1);
    out[5] = (-MU * z) / r3 + k * z * (zz - 3);
  }

  const k1 = new Float64Array(6), k2 = new Float64Array(6), k3 = new Float64Array(6), k4 = new Float64Array(6), tmp = new Float64Array(6);
  function rk4(s, h) {
    deriv(s, k1);
    for (let i = 0; i < 6; i++) tmp[i] = s[i] + 0.5 * h * k1[i];
    deriv(tmp, k2);
    for (let i = 0; i < 6; i++) tmp[i] = s[i] + 0.5 * h * k2[i];
    deriv(tmp, k3);
    for (let i = 0; i < 6; i++) tmp[i] = s[i] + h * k3[i];
    deriv(tmp, k4);
    for (let i = 0; i < 6; i++) s[i] += (h / 6) * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]);
  }

  /** Unit radial, transverse and normal vectors for a state {position, velocity}. */
  function rtn(st) {
    const p = st.position, v = st.velocity;
    const rn = Math.hypot(p.x, p.y, p.z);
    const R = [p.x / rn, p.y / rn, p.z / rn];
    const n = [p.y * v.z - p.z * v.y, p.z * v.x - p.x * v.z, p.x * v.y - p.y * v.x];
    const nn = Math.hypot(n[0], n[1], n[2]);
    const N = [n[0] / nn, n[1] / nn, n[2] / nn];
    const T = [N[1] * R[2] - N[2] * R[1], N[2] * R[0] - N[0] * R[2], N[0] * R[1] - N[1] * R[0]];
    return { R, T, N };
  }

  function dirVector(st, dir) {
    const f = rtn(st), d = DIRECTIONS[dir];
    const a = f[d.axis];
    return [a[0] * d.sign, a[1] * d.sign, a[2] * d.sign];
  }

  /** Displacement (km) caused by a burn of `dv` km/s along `u`, sampled every H s
   *  from `t0` for `steps` steps. Returns Float64Array(3 * (steps + 1)). */
  function displacement(st, u, dv, steps) {
    const p = st.position, v = st.velocity;
    const a = new Float64Array([p.x, p.y, p.z, v.x, v.y, v.z]);
    const b = new Float64Array([p.x, p.y, p.z, v.x + u[0] * dv, v.y + u[1] * dv, v.z + u[2] * dv]);
    const out = new Float64Array(3 * (steps + 1));
    for (let j = 1; j <= steps; j++) {
      rk4(a, H);
      rk4(b, H);
      out[j * 3] = b[0] - a[0];
      out[j * 3 + 1] = b[1] - a[1];
      out[j * 3 + 2] = b[2] - a[2];
    }
    return out;
  }

  // ---------------------------------------------------------------- //
  // Encounter
  // ---------------------------------------------------------------- //
  /**
   * @param {object} o
   * @param {(ms:number)=>({position,velocity}|null)} o.mover  SGP4 state of the maneuvering object
   * @param {(ms:number)=>({position,velocity}|null)} o.other  SGP4 state of the other object
   * @param {number} o.tca     time of closest approach, ms since epoch
   * @param {number} [o.window] half-width of the search window around TCA, ms (default 10 min)
   * @param {number} [o.trail]  how far past TCA to keep the post-burn path for display, ms (default 30 min)
   */
  function Encounter(o) {
    this.mover = o.mover;
    this.other = o.other;
    this.tca = o.tca;
    this.window = o.window || 600e3;
    this.trail = Math.max(this.window, o.trail || 1800e3);
    this.g0 = this.tca - this.window;
    this.n = Math.round((2 * this.window) / (H * 1000)) + 1;

    // Relative position on the search grid, from SGP4.
    this.rho = new Float64Array(this.n * 3);
    this.ok = true;
    for (let j = 0; j < this.n; j++) {
      const t = this.g0 + j * H * 1000;
      const a = this.mover(t), b = this.other(t);
      if (!a || !b) { this.ok = false; break; }
      this.rho[j * 3] = a.position.x - b.position.x;
      this.rho[j * 3 + 1] = a.position.y - b.position.y;
      this.rho[j * 3 + 2] = a.position.z - b.position.z;
    }
    this.nominal = this.ok ? this.refine(this.closest(null, 0), null, 0) : null;

    // Encounter frame: z along the relative velocity at TCA, x the other
    // object's radial direction projected into the plane, y completing it.
    // Miss vectors lie (almost exactly) in this plane.
    this.frame = null;
    const a = this.ok && this.mover(this.tca), b = this.ok && this.other(this.tca);
    if (a && b && a.velocity && b.velocity && isFinite(b.velocity.x)) {
      const w = [a.velocity.x - b.velocity.x, a.velocity.y - b.velocity.y, a.velocity.z - b.velocity.z];
      const wn = Math.hypot(w[0], w[1], w[2]);
      if (wn > 1e-6) {
        const z = w.map((c) => c / wn);
        const r = rtn(b).R, rz = r[0] * z[0] + r[1] * z[1] + r[2] * z[2];
        let x = [r[0] - rz * z[0], r[1] - rz * z[1], r[2] - rz * z[2]];
        const xn = Math.hypot(x[0], x[1], x[2]);
        x = x.map((c) => c / xn);
        const y = [z[1] * x[2] - z[2] * x[1], z[2] * x[0] - z[0] * x[2], z[0] * x[1] - z[1] * x[0]];
        this.frame = { x, y, z, speed: wn };
      }
    }
    this.responses = new Map();
  }

  /** Burn epoch for a lead time, snapped so the integration lands on the grid. */
  Encounter.prototype.burnTime = function (leadMs) {
    const stepMs = H * 1000;
    const steps = Math.max(1, Math.ceil((leadMs - this.window) / stepMs));
    return this.g0 - steps * stepMs;
  };

  /** Closest approach over the grid, with the burn's displacement `dr` (sampled
   *  on the grid, km per unit `scale`) added to the mover. Fits a parabola to
   *  the squared range, which is exact for straight-line relative motion. */
  Encounter.prototype.closest = function (dr, scale, off) {
    const n = this.n, rho = this.rho;
    off = off || 0;
    const d2 = (j) => {
      let x = rho[j * 3], y = rho[j * 3 + 1], z = rho[j * 3 + 2];
      if (dr) { const q = (off + j) * 3; x += scale * dr[q]; y += scale * dr[q + 1]; z += scale * dr[q + 2]; }
      return x * x + y * y + z * z;
    };
    let bj = 0, bv = Infinity;
    for (let j = 0; j < n; j++) { const v = d2(j); if (v < bv) { bv = v; bj = j; } }
    let t = bj, v = bv;
    if (bj > 0 && bj < n - 1) {
      const a = d2(bj - 1), c = d2(bj + 1);
      const den = a - 2 * bv + c;
      if (den > 0) {
        const x = (0.5 * (a - c)) / den;
        t = bj + x;
        v = bv - 0.25 * (a - c) * x;
      }
    }
    let vec = [rho[bj * 3], rho[bj * 3 + 1], rho[bj * 3 + 2]];
    if (dr) { const q = (off + bj) * 3; vec = [vec[0] + scale * dr[q], vec[1] + scale * dr[q + 1], vec[2] + scale * dr[q + 2]]; }
    return { miss: Math.sqrt(Math.max(0, v)), ms: this.g0 + t * H * 1000, edge: bj === 0 || bj === n - 1, vec };
  };

  /** Polish a grid closest approach against the exact SGP4 states (the burn
   *  displacement is interpolated, it varies slowly). Golden-section search
   *  over one grid step either side, to ~1 ms. Used for every number shown;
   *  the planner's inner search uses the cheaper grid fit. */
  Encounter.prototype.refine = function (ca, dr, off) {
    const stepMs = H * 1000;
    const rel = (ms) => {
      const a = this.mover(ms), b = this.other(ms);
      if (!a || !b) return null;
      let v = [a.position.x - b.position.x, a.position.y - b.position.y, a.position.z - b.position.z];
      if (dr) {
        const x = (ms - this.g0) / stepMs + off, j = Math.min(Math.floor(x), dr.length / 3 - 2), f = x - j, q = j * 3;
        v = [v[0] + dr[q] + f * (dr[q + 3] - dr[q]), v[1] + dr[q + 1] + f * (dr[q + 4] - dr[q + 1]), v[2] + dr[q + 2] + f * (dr[q + 5] - dr[q + 2])];
      }
      return v;
    };
    const f = (ms) => { const v = rel(ms); return v ? Math.hypot(v[0], v[1], v[2]) : Infinity; };
    let lo = Math.max(this.g0, ca.ms - stepMs), hi = Math.min(this.g0 + (this.n - 1) * stepMs, ca.ms + stepMs);
    const g = (Math.sqrt(5) - 1) / 2;
    let c = hi - g * (hi - lo), d = lo + g * (hi - lo), fc = f(c), fd = f(d);
    for (let i = 0; i < 40 && hi - lo > 1; i++) {
      if (fc < fd) { hi = d; d = c; fd = fc; c = hi - g * (hi - lo); fc = f(c); }
      else { lo = c; c = d; fc = fd; d = lo + g * (hi - lo); fd = f(d); }
    }
    const ms = 0.5 * (lo + hi), vec = rel(ms);
    if (!vec) return ca;
    return { miss: Math.hypot(vec[0], vec[1], vec[2]), ms, edge: ca.edge, vec };
  };

  /** Mover-minus-other vector at closest approach, in encounter-plane
   *  coordinates [x, y] (km). Motion along the relative velocity drops out. */
  Encounter.prototype.planeCoords = function (vec) {
    const f = this.frame;
    if (!f || !vec) return null;
    return [vec[0] * f.x[0] + vec[1] * f.x[1] + vec[2] * f.x[2], vec[0] * f.y[0] + vec[1] * f.y[1] + vec[2] * f.y[2]];
  };

  /** Range (km) on grid point j, nominal or with a burn result applied. */
  Encounter.prototype.rangeAt = function (j, res) {
    let x = this.rho[j * 3], y = this.rho[j * 3 + 1], z = this.rho[j * 3 + 2];
    if (res) {
      const q = (Math.round((this.g0 - res.tb) / (H * 1000)) + j) * 3;
      x += res.dr[q]; y += res.dr[q + 1]; z += res.dr[q + 2];
    }
    return Math.hypot(x, y, z);
  };

  /** Displacement per m/s for (lead, direction), from a 1 cm/s probe burn. */
  Encounter.prototype.response = function (leadMs, dir) {
    const key = leadMs + ":" + dir;
    let r = this.responses.get(key);
    if (r) return r;
    const tb = this.burnTime(leadMs);
    const st = this.mover(tb);
    if (!st) return null;
    const off = Math.round((this.g0 - tb) / (H * 1000));
    const probe = 1e-5; // km/s = 1 cm/s
    const d = displacement(st, dirVector(st, dir), probe, off + this.n - 1);
    for (let i = 0; i < d.length; i++) d[i] /= probe * 1000; // km per (m/s)
    r = { tb, off, dr: d };
    this.responses.set(key, r);
    return r;
  };

  /** Full nonlinear evaluation of a burn {leadMs, dir, dv (m/s)}. */
  Encounter.prototype.evaluate = function (burn) {
    const tb = this.burnTime(burn.leadMs);
    const st = this.mover(tb);
    if (!st) return null;
    const off = Math.round((this.g0 - tb) / (H * 1000));
    const steps = off + Math.round((this.window + this.trail) / (H * 1000));
    const u = dirVector(st, burn.dir);
    const dr = displacement(st, u, burn.dv / 1000, steps);
    const ca = this.refine(this.closest(dr, 1, off), dr, off);
    return { burn, tb, step: H * 1000, dr, steps, miss: ca.miss, ms: ca.ms, edge: ca.edge, vec: ca.vec, burnState: st, dirVec: u };
  };

  /** Smallest delta-v (m/s) along (lead, dir) that reaches `targetKm`, or null. */
  Encounter.prototype.minimumDv = function (leadMs, dir, targetKm, maxDv) {
    if (this.nominal.miss >= targetKm) return 0;
    const r = this.response(leadMs, dir);
    if (!r) return null;
    const f = (s) => this.closest(r.dr, s, r.off).miss;
    maxDv = maxDv || 5;
    // Log scan from 0.1 mm/s, then bisection on the first bracket.
    let lo = 0, hi = null;
    for (let s = 1e-4; s <= maxDv * 1.0001; s *= 1.15) {
      if (f(s) >= targetKm) { hi = s; break; }
      lo = s;
    }
    if (hi == null) return null;
    for (let i = 0; i < 40 && hi - lo > 1e-6; i++) {
      const m = 0.5 * (lo + hi);
      if (f(m) >= targetKm) hi = m; else lo = m;
    }
    return hi;
  };

  /**
   * Cheapest single-burn plan for each lead time.
   * @returns {{leadMs, dir, dv, result}[]} one row per lead (dv null if unreachable)
   */
  Encounter.prototype.plan = function (targetKm, leadsMs, maxDv) {
    maxDv = maxDv || 5;
    return leadsMs.map((leadMs) => {
      let best = null;
      for (let dir = 0; dir < DIRECTIONS.length; dir++) {
        const dv = this.minimumDv(leadMs, dir, targetKm, maxDv);
        if (dv != null && (!best || dv < best.dv)) best = { leadMs, dir, dv };
      }
      if (!best) return { leadMs, dir: null, dv: null, result: null };
      // Check with the full nonlinear integration; nudge up if it falls short.
      let res = this.evaluate(best);
      for (let i = 0; i < 6 && res && res.miss < targetKm && best.dv > 0; i++) {
        best.dv *= Math.min(1.5, (targetKm / Math.max(res.miss, 1e-6)) * 1.002);
        res = this.evaluate(best);
      }
      return { ...best, result: res };
    });
  };

  /** Displacement (km) of a burn result at time ms: [0,0,0] before the burn, null past the stored arc. */
  function offsetAt(res, ms) {
    if (!res || ms < res.tb) return [0, 0, 0];
    const x = (ms - res.tb) / res.step;
    const j = Math.floor(x);
    if (j >= res.steps) return null;
    const f = x - j, d = res.dr, q = j * 3;
    return [d[q] + f * (d[q + 3] - d[q]), d[q + 1] + f * (d[q + 4] - d[q + 1]), d[q + 2] + f * (d[q + 5] - d[q + 2])];
  }

  return { Encounter, DIRECTIONS, offsetAt, rtn, displacement, STEP_S: H };
});
