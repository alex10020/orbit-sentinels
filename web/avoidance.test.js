/* Tests for the avoidance planner.  Run:  node web/avoidance.test.js
 * (test_sentinel.py runs this too when Node is installed.)
 */
"use strict";
const assert = require("assert");
const path = require("path");
const sat = require(path.join(__dirname, "vendor", "satellite.min.js"));
const A = require(path.join(__dirname, "avoidance.js"));

const L1 = "1 25544U 98067A   24079.54791667  .00016717  00000-0  30074-3 0  9994";
const L2 = "2 25544  51.6400 208.9163 0004378  90.0000 270.0000 15.50000000    05";
const rec = sat.twoline2satrec(L1, L2);
const jdOf = (ms) => ms / 86400000 + 2440587.5;
const iss = (ms) => sat.sgp4(rec, (jdOf(ms) - rec.jdsatepoch) * 1440);
const EPOCH = (rec.jdsatepoch - 2440587.5) * 86400000;
const PERIOD = ((2 * Math.PI) / rec.no) * 60e3;
const TCA = EPOCH + 6 * 3600e3;

const sub = (a, b) => [a.x - b[0], a.y - b[1], a.z - b[2]];
const dot = (a, b) => a[0] * b[0] + a[1] * b[1] + a[2] * b[2];

// A synthetic intruder crossing the ISS track at TCA, `miss` km radially
// above it, at 10 km/s along orbit-normal (head-on crossing geometry).
function intruder(miss) {
  const s = iss(TCA);
  const f = A.rtn(s);
  const p0 = [s.position.x + f.R[0] * miss, s.position.y + f.R[1] * miss, s.position.z + f.R[2] * miss];
  const w = f.N.map((c) => c * 10);
  return (ms) => {
    const dt = (ms - TCA) / 1000;
    return { position: { x: p0[0] + w[0] * dt, y: p0[1] + w[1] * dt, z: p0[2] + w[2] * dt }, velocity: { x: w[0], y: w[1], z: w[2] } };
  };
}

const tests = {
  "integrated burn displacement matches Clohessy-Wiltshire": () => {
    // Tangential 10 cm/s burn on a near-circular orbit; compare radial and
    // along-track displacement one and a half orbits later with the CW solution.
    const st = iss(EPOCH);
    const dv = 1e-4; // km/s
    const u = A.rtn(st).T;
    const t = 1.5 * PERIOD / 1000;
    const steps = Math.round(t / A.STEP_S);
    const d = A.displacement(st, u, dv, steps);
    const end = iss(EPOCH + steps * A.STEP_S * 1000);
    const f = A.rtn(end);
    const q = steps * 3;
    const dr = [d[q], d[q + 1], d[q + 2]];
    const n = (2 * Math.PI) / (PERIOD / 1000);
    const T = steps * A.STEP_S;
    const radial = (2 * dv / n) * (1 - Math.cos(n * T));
    const along = (4 * dv / n) * Math.sin(n * T) - 3 * dv * T;
    const gotR = dot(dr, f.R), gotT = dot(dr, f.T);
    assert.ok(Math.abs(gotR - radial) < 0.05 * Math.abs(radial) + 0.005, `radial ${gotR} vs CW ${radial}`);
    assert.ok(Math.abs(gotT - along) < 0.05 * Math.abs(along), `along-track ${gotT} vs CW ${along}`);
  },

  "zero delta-v reproduces the nominal miss": () => {
    const enc = new A.Encounter({ mover: iss, other: intruder(0.15), tca: TCA });
    assert.ok(Math.abs(enc.nominal.miss - 0.15) < 0.002, `nominal ${enc.nominal.miss}`);
    const r = enc.evaluate({ leadMs: PERIOD, dir: 0, dv: 0 });
    assert.ok(Math.abs(r.miss - enc.nominal.miss) < 1e-9);
  },

  "grid closest approach agrees with a brute-force search": () => {
    const other = intruder(0.15);
    const enc = new A.Encounter({ mover: iss, other, tca: TCA });
    const res = enc.evaluate({ leadMs: 2 * PERIOD, dir: 0, dv: 0.05 });
    let best = Infinity;
    for (let ms = res.ms - 3000; ms <= res.ms + 3000; ms += 2) {
      const o = A.offsetAt(res, ms), a = iss(ms).position, b = other(ms).position;
      best = Math.min(best, Math.hypot(a.x + o[0] - b.x, a.y + o[1] - b.y, a.z + o[2] - b.z));
    }
    assert.ok(Math.abs(best - res.miss) < 0.0003, `brute ${best} vs grid ${res.miss}`);
    assert.ok(res.miss > 0.15, "a prograde burn should open the miss distance");
  },

  "planner reaches the target and earlier burns cost less": () => {
    const enc = new A.Encounter({ mover: iss, other: intruder(0.12), tca: TCA });
    const rows = enc.plan(2.0, [0.5 * PERIOD, 1 * PERIOD, 3 * PERIOD]);
    for (const r of rows) {
      assert.ok(r.dv != null && r.dv > 0 && r.dv < 2, `dv ${r.dv}`);
      assert.ok(r.result.miss >= 2.0 - 1e-6, `verified miss ${r.result.miss}`);
      assert.ok(r.result.miss < 2.3, `not grossly over target: ${r.result.miss}`);
    }
    assert.ok(rows[2].dv < rows[0].dv, `3 orbits ${rows[2].dv} should beat half an orbit ${rows[0].dv}`);
  },

  "encounter-plane coordinates recover the miss geometry": () => {
    // The intruder sits 0.15 km radially above the ISS, so the ISS-minus-
    // intruder miss vector points radially down: x = -0.15, y = 0.
    const enc = new A.Encounter({ mover: iss, other: intruder(0.15), tca: TCA });
    const [x, y] = enc.planeCoords(enc.nominal.vec);
    assert.ok(Math.abs(x + 0.15) < 0.002 && Math.abs(y) < 0.002, `plane ${x}, ${y}`);
    assert.ok(Math.abs(enc.frame.speed - Math.hypot(10, 7.66)) < 0.1, `speed ${enc.frame.speed}`);
    for (let j = 0; j < enc.n; j += 40) assert.ok(isFinite(enc.rangeAt(j)));
  },

  "no plan needed when already above target": () => {
    const enc = new A.Encounter({ mover: iss, other: intruder(3.0), tca: TCA });
    assert.strictEqual(enc.minimumDv(PERIOD, 0, 2.0), 0);
  },

  "displacement is zero before the burn": () => {
    const enc = new A.Encounter({ mover: iss, other: intruder(0.2), tca: TCA });
    const res = enc.evaluate({ leadMs: PERIOD, dir: 2, dv: 0.1 });
    assert.deepStrictEqual(A.offsetAt(res, res.tb - 1000), [0, 0, 0]);
    assert.strictEqual(A.offsetAt(res, TCA + 3 * 3600e3), null);
  },
};

let failed = 0;
for (const [name, fn] of Object.entries(tests)) {
  try { fn(); console.log(`PASS  ${name}`); }
  catch (e) { failed++; console.log(`FAIL  ${name}\n      ${e.message}`); }
}
console.log(`\n${Object.keys(tests).length - failed}/${Object.keys(tests).length} avoidance tests passed.`);
process.exit(failed ? 1 : 0);
