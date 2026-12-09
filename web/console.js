/* Sentinel Console -- interactive 3D view of an Orbital Sentinel forecast.
 *
 * Data comes from console.py as window.SENTINEL. Frames:
 *   - Everything orbital is drawn in TEME (treated as inertial), in km, inside
 *     the `eci` group, which maps ECI z to screen-up and km to 1/1000 units.
 *   - The Earth mesh rotates inside that group by GMST, so the coastlines sit
 *     under the right ground track.
 * Propagation:
 *   - A Web Worker runs satellite.js SGP4 for the whole catalog and returns
 *     position + velocity at one instant. The vertex shader extrapolates each
 *     object from that state (two-body, second order) to the current clock, so
 *     motion is smooth between worker updates at any time warp.
 */
(() => {
  "use strict";

  const D = window.SENTINEL;
  const sat = window.satellite;
  const MU = 398600.4418;
  const RE = 6378.137;
  const KM = 0.001; // world units per km

  const META = D.meta;
  const OBJ = D.objects;
  const AL = D.alerts;
  const N = OBJ.norad.length;
  const M = AL.t.length;
  const START = META.start_ms;
  const SPAN = META.hours * 3600e3;
  const END = START + SPAN;

  const TYPE_NAMES = ["Payloads", "Rocket bodies", "Debris", "Other"];
  const css = getComputedStyle(document.documentElement);
  const cssColor = (name) => css.getPropertyValue(name).trim();
  const TYPE_COLORS = ["--payload", "--rocket", "--debris", "--other"].map(cssColor);
  const SEV_COLORS = ["--crit", "--warn", "--watch"].map(cssColor);
  const COLOR_A = cssColor("--obj-a");
  const COLOR_B = cssColor("--obj-b");
  const COLOR_BURN = cssColor("--burn");
  const AV = window.Avoidance;
  const LEAD_ORBITS = [0.5, 1, 2, 4];
  const SPEEDS = [1, 10, 60, 300, 1200, 3600];

  const byNorad = new Map();
  OBJ.norad.forEach((n, i) => byNorad.set(n, i));
  const evA = AL.n1.map((n) => byNorad.get(n));
  const evB = AL.n2.map((n) => byNorad.get(n));
  const severity = (miss) => (miss < 1 ? 0 : miss < 2.5 ? 1 : 2);
  const evSev = AL.miss.map(severity);
  // reduce, not Math.max(...arr): spreading 100k+ alerts overflows the call stack
  const maxMiss = Math.max(META.threshold_km || 5, AL.miss.reduce((m, v) => (v > m ? v : m), 0));
  // Owner colouring: three largest owners plus Other (only for pages built --from-db)
  const OWNERS = D.dash && D.dash.owners && OBJ.owner ? D.dash.owners : null;
  const OWNER_COLORS = ["#338ced", "#e76624", "#00a888", "#7d8aa0"];

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const jdOf = (ms) => ms / 86400000 + 2440587.5;
  const fmtNum = (v) => (v == null ? "—" : Number(v).toLocaleString("en-US"));
  const pad = (n) => String(n).padStart(2, "0");
  const fmtUTC = (ms) => {
    const d = new Date(ms);
    return `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`;
  };
  const fmtShort = (ms) => {
    const d = new Date(ms);
    return `${pad(d.getUTCDate())}/${pad(d.getUTCMonth() + 1)} ${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}`;
  };
  const fmtDur = (s) => {
    const sign = s < 0 ? "−" : "+";
    s = Math.abs(s);
    if (s < 120) return `${sign}${s.toFixed(1)} s`;
    if (s < 7200) return `${sign}${(s / 60).toFixed(1)} min`;
    return `${sign}${(s / 3600).toFixed(1)} h`;
  };
  const fmtPc = (v) => (v == null ? "—" : v < 1e-12 ? "< 1e-12" : v.toExponential(1));
  const fmtKm = (km) => (km < 1 ? `${(km * 1000).toFixed(0)} m` : km < 100 ? `${km.toFixed(2)} km` : `${km.toFixed(0)} km`);

  // ------------------------------------------------------------------ //
  // Main-thread SGP4 (selected objects, range curves, verification)
  // ------------------------------------------------------------------ //
  const satrecs = new Map();
  function satrecOf(i) {
    let s = satrecs.get(i);
    if (!s) {
      s = sat.twoline2satrec(OBJ.l1[i], OBJ.l2[i]);
      satrecs.set(i, s);
    }
    return s;
  }
  function stateAt(i, ms) {
    const s = satrecOf(i);
    const r = sat.sgp4(s, (jdOf(ms) - s.jdsatepoch) * 1440);
    const p = r && r.position;
    const r2 = p ? p.x * p.x + p.y * p.y + p.z * p.z : NaN;
    if (!(r2 > 6300 * 6300 && r2 < 1e10)) return null; // same rule as the worker
    return r;
  }
  function periodMin(i) {
    const s = satrecOf(i);
    return (2 * Math.PI) / s.no; // no is rad/min
  }
  function separation(a, b, ms) {
    const sa = stateAt(a, ms), sb = stateAt(b, ms);
    if (!sa || !sb) return NaN;
    const p = sa.position, q = sb.position;
    return Math.hypot(p.x - q.x, p.y - q.y, p.z - q.z);
  }

  // ------------------------------------------------------------------ //
  // Scene
  // ------------------------------------------------------------------ //
  const stage = $("stage");
  const renderer = new THREE.WebGLRenderer({ antialias: true, alpha: false });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
  renderer.setClearColor(cssColor("--bg"));
  renderer.domElement.className = "gl";
  stage.prepend(renderer.domElement);

  const scene = new THREE.Scene();
  const camera = new THREE.PerspectiveCamera(42, 1, 0.002, 2000);
  const eci = new THREE.Group();
  eci.rotation.x = -Math.PI / 2; // ECI z -> world y (north up)
  eci.scale.setScalar(KM);
  scene.add(eci);

  const eciToWorld = (p, out = new THREE.Vector3()) => out.set(p.x * KM, p.z * KM, -p.y * KM);

  // Stars
  {
    const n = 2500, arr = new Float32Array(n * 3);
    for (let i = 0; i < n; i++) {
      const u = Math.random() * 2 - 1, th = Math.random() * Math.PI * 2, r = 900;
      const s = Math.sqrt(1 - u * u);
      arr.set([r * s * Math.cos(th), r * u, r * s * Math.sin(th)], i * 3);
    }
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(arr, 3));
    const stars = new THREE.Points(g, new THREE.PointsMaterial({ color: 0x55657d, size: 1.2, sizeAttenuation: false }));
    stars.frustumCulled = false;
    scene.add(stars);
  }

  // Earth texture from the coastline rings
  function earthTexture() {
    const W = 4096, H = 2048;
    const c = document.createElement("canvas");
    c.width = W; c.height = H;
    const g = c.getContext("2d");
    g.fillStyle = "#0a1a2e";
    g.fillRect(0, 0, W, H);
    const X = (lon) => ((lon + 180) / 360) * W;
    const Y = (lat) => ((90 - lat) / 180) * H;
    // 15° graticule
    g.strokeStyle = "rgba(110,170,230,0.09)";
    g.lineWidth = 1.5;
    for (let lon = -180; lon <= 180; lon += 15) { g.beginPath(); g.moveTo(X(lon), 0); g.lineTo(X(lon), H); g.stroke(); }
    for (let lat = -75; lat <= 75; lat += 15) { g.beginPath(); g.moveTo(0, Y(lat)); g.lineTo(W, Y(lat)); g.stroke(); }
    g.beginPath();
    for (const ring of D.land) {
      ring.forEach(([lon, lat], k) => (k ? g.lineTo(X(lon), Y(lat)) : g.moveTo(X(lon), Y(lat))));
      g.closePath();
    }
    g.fillStyle = "#1c3450";
    g.fill("evenodd");
    // country borders (world-atlas arcs); break a line where it crosses the antimeridian
    if (D.borders && D.borders.length) {
      g.beginPath();
      for (const line of D.borders) {
        line.forEach(([lon, lat], k) => {
          if (k && Math.abs(lon - line[k - 1][0]) < 180) g.lineTo(X(lon), Y(lat));
          else g.moveTo(X(lon), Y(lat));
        });
      }
      g.strokeStyle = "rgba(140,200,255,0.30)";
      g.lineWidth = 1.4;
      g.stroke();
    }
    g.beginPath();
    for (const ring of D.land) {
      ring.forEach(([lon, lat], k) => (k ? g.lineTo(X(lon), Y(lat)) : g.moveTo(X(lon), Y(lat))));
      g.closePath();
    }
    g.strokeStyle = "rgba(140,200,255,0.55)";
    g.lineWidth = 2.2;
    g.stroke();
    // equator and prime meridian on top, so the orientation reads at a glance
    g.strokeStyle = "rgba(255,216,77,0.45)";
    g.lineWidth = 2.5;
    g.beginPath(); g.moveTo(0, Y(0)); g.lineTo(W, Y(0)); g.stroke();
    g.strokeStyle = "rgba(255,216,77,0.30)";
    g.beginPath(); g.moveTo(X(0), 0); g.lineTo(X(0), H); g.stroke();
    const tex = new THREE.CanvasTexture(c);
    tex.anisotropy = renderer.capabilities.getMaxAnisotropy();
    return tex;
  }

  const sunWorld = new THREE.Vector3(1, 0, 0);
  const earthGeo = new THREE.SphereGeometry(RE, 128, 64);
  earthGeo.rotateX(Math.PI / 2); // pole on local +z, longitude 0 on +x
  const earthMat = new THREE.ShaderMaterial({
    uniforms: { map: { value: earthTexture() }, sunDir: { value: sunWorld } },
    vertexShader: `
      varying vec2 vUv; varying vec3 vN;
      void main() {
        vUv = uv;
        vN = normalize(mat3(modelMatrix) * normal);
        gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0);
      }`,
    fragmentShader: `
      uniform sampler2D map; uniform vec3 sunDir;
      varying vec2 vUv; varying vec3 vN;
      void main() {
        float d = dot(normalize(vN), normalize(sunDir));
        float day = smoothstep(-0.12, 0.28, d);
        vec3 c = texture2D(map, vUv).rgb;
        vec3 col = c * (0.42 + 1.05 * day) + vec3(0.02, 0.05, 0.10) * day;
        gl_FragColor = vec4(col, 1.0);
      }`,
  });
  const earth = new THREE.Mesh(earthGeo, earthMat);
  eci.add(earth);

  const atmo = new THREE.Mesh(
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
          float f = pow(clamp(1.0 + dot(normalize(vN), normalize(-vP)) * 1.0, 0.0, 1.0), 4.0);
          gl_FragColor = vec4(0.30, 0.62, 1.0, 1.0) * f * 0.9;
        }`,
    })
  );
  eci.add(atmo);

  // Rotation axis through the poles (ECI z), labelled N and S on screen.
  const POLE_LEN = RE * 1.32;
  {
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(new Float32Array([0, 0, -POLE_LEN, 0, 0, POLE_LEN]), 3));
    const axis = new THREE.Line(g, new THREE.LineBasicMaterial({ color: 0xdbe6f5, transparent: true, opacity: 0.35 }));
    axis.frustumCulled = false;
    eci.add(axis);
  }

  // ------------------------------------------------------------------ //
  // Catalog points (GPU extrapolated)
  // ------------------------------------------------------------------ //
  const objGeo = new THREE.BufferGeometry();
  const posAttr = new THREE.BufferAttribute(new Float32Array(N * 3), 3);
  const velAttr = new THREE.BufferAttribute(new Float32Array(N * 3), 3);
  const aliveAttr = new THREE.BufferAttribute(new Float32Array(N), 1);
  const kindAttr = new THREE.BufferAttribute(Float32Array.from(OBJ.type), 1);
  const ownerAttr = new THREE.BufferAttribute(Float32Array.from(OWNERS ? OBJ.owner : new Array(N).fill(0)), 1);
  [posAttr, velAttr, aliveAttr].forEach((a) => a.setUsage(THREE.DynamicDrawUsage));
  objGeo.setAttribute("position", posAttr);
  objGeo.setAttribute("vel", velAttr);
  objGeo.setAttribute("alive", aliveAttr);
  objGeo.setAttribute("kind", kindAttr);
  objGeo.setAttribute("owner", ownerAttr);
  const boidAttr = new THREE.BufferAttribute(new Float32Array(N), 1); // 1 = steering now, fades after
  boidAttr.setUsage(THREE.DynamicDrawUsage);
  objGeo.setAttribute("boid", boidAttr);

  const motionGLSL = `
    vec3 extrapolate(vec3 p, vec3 v, float dt) {
      float r = length(p);
      return p + v * dt - 0.5 * ${MU.toFixed(4)} * p / (r * r * r) * dt * dt;
    }`;
  const objMat = new THREE.ShaderMaterial({
    transparent: true, depthWrite: false,
    uniforms: {
      dt: { value: 0 }, fade: { value: 0 }, dim: { value: 1 },
      show: { value: new THREE.Vector4(1, 1, 1, 1) },
      size: { value: 2.2 * renderer.getPixelRatio() },
      c0: { value: new THREE.Color(TYPE_COLORS[0]) }, c1: { value: new THREE.Color(TYPE_COLORS[1]) },
      c2: { value: new THREE.Color(TYPE_COLORS[2]) }, c3: { value: new THREE.Color(TYPE_COLORS[3]) },
      byOwner: { value: 0 }, boidsOn: { value: 0 }, cb: { value: new THREE.Color(COLOR_BURN) },
      o0: { value: new THREE.Color(OWNER_COLORS[0]) }, o1: { value: new THREE.Color(OWNER_COLORS[1]) },
      o2: { value: new THREE.Color(OWNER_COLORS[2]) }, o3: { value: new THREE.Color(OWNER_COLORS[3]) },
    },
    vertexShader: `
      attribute vec3 vel; attribute float alive; attribute float kind; attribute float owner; attribute float boid;
      uniform float dt, fade, dim, size, byOwner, boidsOn; uniform vec4 show; uniform vec3 c0, c1, c2, c3, o0, o1, o2, o3, cb;
      varying vec3 vColor; varying float vAlpha;
      ${motionGLSL}
      void main() {
        float on = kind < 0.5 ? show.x : kind < 1.5 ? show.y : kind < 2.5 ? show.z : show.w;
        vColor = byOwner > 0.5
          ? (owner < 0.5 ? o0 : owner < 1.5 ? o1 : owner < 2.5 ? o2 : o3)
          : (kind < 0.5 ? c0 : kind < 1.5 ? c1 : kind < 2.5 ? c2 : c3);
        float steering = boidsOn * boid;
        vColor = mix(vColor, cb, steering);
        vec4 mv = modelViewMatrix * vec4(extrapolate(position, vel, dt), 1.0);
        gl_Position = projectionMatrix * mv;
        float zoom = clamp(4.0 / -mv.z, 1.0, 2.6);
        gl_PointSize = alive * on * fade > 0.5 ? size * zoom * (1.0 + 1.6 * steering) : 0.0;
        vAlpha = max(dim * (kind > 1.5 && kind < 2.5 ? 0.75 : 0.95), steering);
      }`,
    fragmentShader: `
      varying vec3 vColor; varying float vAlpha;
      void main() {
        float d = length(gl_PointCoord - 0.5);
        if (d > 0.5) discard;
        gl_FragColor = vec4(vColor, vAlpha * smoothstep(0.5, 0.15, d));
      }`,
  });
  const objPoints = new THREE.Points(objGeo, objMat);
  objPoints.frustumCulled = false;
  eci.add(objPoints);

  // ------------------------------------------------------------------ //
  // Conjunction markers (flash at TCA)
  // ------------------------------------------------------------------ //
  const evGeo = new THREE.BufferGeometry();
  {
    const p = new Float32Array(M * 3), t = new Float32Array(M), sv = new Float32Array(M);
    for (let k = 0; k < M; k++) {
      p[k * 3] = AL.x[k]; p[k * 3 + 1] = AL.y[k]; p[k * 3 + 2] = AL.z[k];
      t[k] = AL.t[k]; sv[k] = evSev[k];
    }
    evGeo.setAttribute("position", new THREE.BufferAttribute(p, 3));
    evGeo.setAttribute("tca", new THREE.BufferAttribute(t, 1));
    evGeo.setAttribute("sev", new THREE.BufferAttribute(sv, 1));
    evGeo.setAttribute("match", new THREE.BufferAttribute(new Float32Array(M).fill(1), 1));
  }
  const evMat = new THREE.ShaderMaterial({
    transparent: true, depthWrite: false, blending: THREE.AdditiveBlending,
    uniforms: {
      now: { value: 0 }, win: { value: 60 }, flashes: { value: 1 }, history: { value: 0 },
      pr: { value: renderer.getPixelRatio() },
      s0: { value: new THREE.Color(SEV_COLORS[0]) }, s1: { value: new THREE.Color(SEV_COLORS[1]) }, s2: { value: new THREE.Color(SEV_COLORS[2]) },
    },
    vertexShader: `
      attribute float tca, sev, match;
      uniform float now, win, flashes, history, pr; uniform vec3 s0, s1, s2;
      varying vec3 vColor; varying float vA; varying float vFlash;
      void main() {
        float flash = flashes * (1.0 - smoothstep(0.0, win, abs(now - tca)));
        float past = now >= tca ? history : 0.0;
        vA = max(flash, past * 0.45) * match;
        vFlash = flash;
        vColor = sev < 0.5 ? s0 : sev < 1.5 ? s1 : s2;
        vec4 mv = modelViewMatrix * vec4(position, 1.0);
        gl_Position = projectionMatrix * mv;
        gl_PointSize = vA > 0.01 ? mix(3.5, 26.0, flash) * pr : 0.0;
      }`,
    fragmentShader: `
      varying vec3 vColor; varying float vA; varying float vFlash;
      void main() {
        float d = length(gl_PointCoord - 0.5) * 2.0;
        if (d > 1.0) discard;
        float core = smoothstep(0.35, 0.0, d);
        float ring = smoothstep(0.12, 0.0, abs(d - 0.75)) * vFlash;
        float glow = (1.0 - d) * 0.5;
        gl_FragColor = vec4(vColor * (core + ring + glow), 1.0) * vA;
      }`,
  });
  const evPoints = new THREE.Points(evGeo, evMat);
  evPoints.frustumCulled = false;
  eci.add(evPoints);

  // ------------------------------------------------------------------ //
  // Selection overlays: highlighted objects, orbits, link line, TCA marker
  // ------------------------------------------------------------------ //
  const hiGeo = new THREE.BufferGeometry();
  hiGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(6), 3));
  hiGeo.setAttribute("color", new THREE.BufferAttribute(new Float32Array([...new THREE.Color(COLOR_A).toArray(), ...new THREE.Color(COLOR_B).toArray()]), 3));
  const hiMat = new THREE.ShaderMaterial({
    transparent: true, depthWrite: false, depthTest: false,
    uniforms: { pr: { value: renderer.getPixelRatio() } },
    vertexShader: `
      attribute vec3 color; uniform float pr; varying vec3 vC;
      void main() { vC = color; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); gl_PointSize = 13.0 * pr; }`,
    fragmentShader: `
      varying vec3 vC;
      void main() {
        float d = length(gl_PointCoord - 0.5) * 2.0;
        if (d > 1.0) discard;
        float a = smoothstep(1.0, 0.8, d) * (d > 0.55 ? 1.0 : 0.0) + smoothstep(0.35, 0.0, d);
        gl_FragColor = vec4(vC, a);
      }`,
  });
  const hiPoints = new THREE.Points(hiGeo, hiMat);
  hiPoints.frustumCulled = false;
  hiPoints.renderOrder = 10;
  hiPoints.visible = false;
  eci.add(hiPoints);

  function makeOrbitLine(color) {
    const g = new THREE.BufferGeometry();
    g.setAttribute("position", new THREE.BufferAttribute(new Float32Array(361 * 3), 3));
    const l = new THREE.Line(g, new THREE.LineBasicMaterial({ color, transparent: true, opacity: 0.75 }));
    l.frustumCulled = false;
    l.visible = false;
    eci.add(l);
    return l;
  }
  const orbitA = makeOrbitLine(COLOR_A);
  const orbitB = makeOrbitLine(COLOR_B);

  const linkGeo = new THREE.BufferGeometry();
  linkGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(6), 3));
  const link = new THREE.Line(linkGeo, new THREE.LineDashedMaterial({ color: 0xffffff, transparent: true, opacity: 0.6, dashSize: 8, gapSize: 6, depthTest: false }));
  link.frustumCulled = false;
  link.visible = false;
  eci.add(link);

  // Avoidance overlays: post-burn position + burn point, post-burn path, link.
  const burnGeo = new THREE.BufferGeometry();
  burnGeo.setAttribute("position", new THREE.BufferAttribute(new Float32Array(6), 3));
  burnGeo.setAttribute("shape", new THREE.BufferAttribute(new Float32Array([0, 1]), 1));
  const burnPoints = new THREE.Points(burnGeo, new THREE.ShaderMaterial({
    transparent: true, depthWrite: false, depthTest: false,
    uniforms: { pr: { value: renderer.getPixelRatio() }, c: { value: new THREE.Color(COLOR_BURN) } },
    vertexShader: `
      attribute float shape; uniform float pr; varying float vS;
      void main() { vS = shape; gl_Position = projectionMatrix * modelViewMatrix * vec4(position, 1.0); gl_PointSize = (shape > 0.5 ? 15.0 : 12.0) * pr; }`,
    fragmentShader: `
      uniform vec3 c; varying float vS;
      void main() {
        vec2 q = gl_PointCoord - 0.5;
        float a;
        if (vS > 0.5) { float d = abs(q.x) + abs(q.y); a = smoothstep(0.5, 0.42, d) * (d > 0.3 ? 1.0 : 0.25); } // burn: diamond
        else { float d = length(q) * 2.0; a = smoothstep(1.0, 0.8, d) * (d > 0.55 ? 1.0 : 0.0) + smoothstep(0.35, 0.0, d); }
        if (a < 0.02) discard;
        gl_FragColor = vec4(c, a);
      }`,
  }));
  burnPoints.frustumCulled = false;
  burnPoints.renderOrder = 11;
  burnPoints.visible = false;
  eci.add(burnPoints);

  const BURN_PATH_MAX = 2000;
  const burnPath = new THREE.Line(new THREE.BufferGeometry(), new THREE.LineBasicMaterial({ color: COLOR_BURN, transparent: true, opacity: 0.9 }));
  burnPath.geometry.setAttribute("position", new THREE.BufferAttribute(new Float32Array(BURN_PATH_MAX * 3), 3));
  burnPath.frustumCulled = false;
  burnPath.visible = false;
  eci.add(burnPath);

  const burnLink = new THREE.Line(new THREE.BufferGeometry(), new THREE.LineDashedMaterial({ color: COLOR_BURN, transparent: true, opacity: 0.8, dashSize: 8, gapSize: 6, depthTest: false }));
  burnLink.geometry.setAttribute("position", new THREE.BufferAttribute(new Float32Array(6), 3));
  burnLink.frustumCulled = false;
  burnLink.visible = false;
  eci.add(burnLink);

  // Sky tiles the worker propagates (camera culling), drawn as outlines 800 km up.
  const TILE_R = RE + 800, TILE_SUB = 4;
  const tileLines = new THREE.LineSegments(new THREE.BufferGeometry(),
    new THREE.LineBasicMaterial({ color: 0x5cc8ff, transparent: true, opacity: 0.28, depthWrite: false }));
  tileLines.geometry.setAttribute("position", new THREE.BufferAttribute(new Float32Array(24 * 12 * 4 * TILE_SUB * 6), 3));
  tileLines.frustumCulled = false;
  tileLines.visible = false;
  eci.add(tileLines);

  // ------------------------------------------------------------------ //
  // Camera control (orbit around a target, fly-to, follow)
  // ------------------------------------------------------------------ //
  const view = {
    target: new THREE.Vector3(), r: 26, theta: 0.6, phi: 1.15,
    fly: null, follow: false,
  };
  function applyCamera() {
    const { target, r, theta, phi } = view;
    camera.position.set(
      target.x + r * Math.sin(phi) * Math.sin(theta),
      target.y + r * Math.cos(phi),
      target.z + r * Math.sin(phi) * Math.cos(theta)
    );
    camera.lookAt(target);
  }
  function flyTo(target, r, ms = 1100) {
    view.fly = { t0: performance.now(), ms, fromT: view.target.clone(), toT: target ? target.clone() : null, fromR: view.r, toR: r };
  }
  const ease = (x) => (x < 0.5 ? 4 * x * x * x : 1 - Math.pow(-2 * x + 2, 3) / 2);

  const pointers = new Map();
  let dragMoved = 0, pinchDist = 0;
  const canvas = renderer.domElement;
  canvas.addEventListener("pointerdown", (e) => {
    canvas.setPointerCapture(e.pointerId);
    pointers.set(e.pointerId, { x: e.clientX, y: e.clientY });
    dragMoved = 0;
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      pinchDist = Math.hypot(a.x - b.x, a.y - b.y);
    }
    canvas.classList.add("dragging");
    hideHint();
  });
  canvas.addEventListener("pointermove", (e) => {
    const p = pointers.get(e.pointerId);
    if (!p) { queuePick(e); return; }
    const dx = e.clientX - p.x, dy = e.clientY - p.y;
    p.x = e.clientX; p.y = e.clientY;
    dragMoved += Math.abs(dx) + Math.abs(dy);
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const d = Math.hypot(a.x - b.x, a.y - b.y);
      if (pinchDist) zoomBy(pinchDist / d);
      pinchDist = d;
      return;
    }
    view.theta -= dx * 0.005;
    view.phi = Math.min(Math.PI - 0.05, Math.max(0.05, view.phi - dy * 0.005));
    view.fly = view.fly && view.fly.toT ? { ...view.fly, toR: null } : null;
    tooltip.style.display = "none";
  });
  const endPointer = (e) => {
    const wasClick = pointers.size === 1 && dragMoved < 5;
    pointers.delete(e.pointerId);
    if (!pointers.size) canvas.classList.remove("dragging");
    if (wasClick && e.type === "pointerup") clickPick(e);
  };
  canvas.addEventListener("pointerup", endPointer);
  canvas.addEventListener("pointercancel", endPointer);
  canvas.addEventListener("pointerleave", () => { overCanvas = false; tooltip.style.display = "none"; });
  function zoomBy(f) {
    view.r = Math.min(120, Math.max(0.01, view.r * f));
    if (view.fly) view.fly.toR = null;
  }
  canvas.addEventListener("wheel", (e) => {
    e.preventDefault();
    zoomBy(Math.exp(e.deltaY * 0.0012));
    hideHint();
  }, { passive: false });

  let hintTimer = setTimeout(hideHint, 9000);
  function hideHint() { $("hint").style.opacity = 0; clearTimeout(hintTimer); }

  // ------------------------------------------------------------------ //
  // Clock
  // ------------------------------------------------------------------ //
  const clock = { ms: START, playing: true, speed: 60 };
  function setTime(ms) {
    clock.ms = Math.min(END, Math.max(START, ms));
    requestState(true);
  }
  function setPlaying(p) {
    clock.playing = p;
    if (p && clock.ms >= END) setTime(START);
    $("play").textContent = p ? "❚❚" : "▶";
  }
  function setSpeed(s) {
    clock.speed = s;
    document.querySelectorAll("#speeds .btn").forEach((b) => b.classList.toggle("on", +b.dataset.s === s));
  }
  $("speeds").innerHTML = SPEEDS.map((s) => `<button class="btn" data-s="${s}" title="${s}× real time">${s >= 60 ? (s >= 3600 ? s / 3600 + "h" : s / 60 + "m") + "/s" : s + "×"}</button>`).join("");
  $("speeds").addEventListener("click", (e) => { const b = e.target.closest(".btn"); if (b) setSpeed(+b.dataset.s); });
  $("play").addEventListener("click", () => setPlaying(!clock.playing));

  // ------------------------------------------------------------------ //
  // Propagation worker
  // ------------------------------------------------------------------ //
  // Camera culling. The sky around the Earth is cut into 24 x 12 tiles of 15° in right
  // ascension and declination (inertial frame). The main thread sends the tiles the camera
  // can see; the worker runs SGP4 only for objects in those tiles. To place an object without
  // propagating it, the worker rotates its last SGP4 position within the orbit plane by the
  // mean motion (good to a fraction of a tile for near-circular orbits over 30 minutes).
  const TILE_RA = 24, TILE_DEC = 12;
  function workerMain() {
    const sat = self.satellite;
    const TILE_RA = 24, TILE_DEC = 12, REFRESH_MS = 1800e3;
    let recs = [], ref = null, refT = null, always = null;
    const tileOf = (x, y, z) => {
      let ra = Math.atan2(y, x); if (ra < 0) ra += 2 * Math.PI;
      const dec = Math.asin(Math.max(-1, Math.min(1, z / Math.hypot(x, y, z))));
      const i = Math.min(TILE_RA - 1, Math.floor(ra / (2 * Math.PI / TILE_RA)));
      const j = Math.min(TILE_DEC - 1, Math.floor((dec + Math.PI / 2) / (Math.PI / TILE_DEC)));
      return j * TILE_RA + i;
    };
    self.onmessage = (e) => {
      const m = e.data;
      if (m.type === "init") {
        recs = m.l1.map((a, i) => { try { return sat.twoline2satrec(a, m.l2[i]); } catch (_) { return null; } });
        ref = new Float64Array(recs.length * 6);            // last SGP4 position + unit orbit normal
        refT = new Float64Array(recs.length).fill(NaN);
        always = Uint8Array.from(recs, (s) => (s && s.ecco > 0.05 ? 1 : 0)); // eccentric: rotation estimate too rough
        self.postMessage({ type: "ready" });
        return;
      }
      const n = recs.length, mask = m.mask;
      const pos = new Float32Array(n * 3), vel = new Float32Array(n * 3), alive = new Float32Array(n);
      let culled = 0;
      for (let i = 0; i < n; i++) {
        const s = recs[i];
        if (!s) continue;
        const age = m.ms - refT[i];
        if (mask && !always[i] && Math.abs(age) < REFRESH_MS) {
          // Rodrigues rotation of the last position about the orbit normal (the position is in-plane)
          const a = s.no * age / 60000, c = Math.cos(a), sn = Math.sin(a), o = i * 6;
          const px = ref[o], py = ref[o + 1], pz = ref[o + 2], hx = ref[o + 3], hy = ref[o + 4], hz = ref[o + 5];
          const x = px * c + (hy * pz - hz * py) * sn, y = py * c + (hz * px - hx * pz) * sn, z = pz * c + (hx * py - hy * px) * sn;
          if (!mask[tileOf(x, y, z)]) { culled++; continue; }
        }
        const r = sat.sgp4(s, (m.jd - s.jdsatepoch) * 1440);
        const p = r && r.position, v = r && r.velocity;
        const r2 = p ? p.x * p.x + p.y * p.y + p.z * p.z : NaN;
        if (!(r2 > 6300 * 6300 && r2 < 1e10)) continue; // decayed, or a degenerate element set
        pos[i * 3] = p.x; pos[i * 3 + 1] = p.y; pos[i * 3 + 2] = p.z;
        vel[i * 3] = v.x; vel[i * 3 + 1] = v.y; vel[i * 3 + 2] = v.z;
        alive[i] = 1;
        const hx = p.y * v.z - p.z * v.y, hy = p.z * v.x - p.x * v.z, hz = p.x * v.y - p.y * v.x, hn = Math.hypot(hx, hy, hz);
        const o = i * 6;
        ref[o] = p.x; ref[o + 1] = p.y; ref[o + 2] = p.z;
        ref[o + 3] = hx / hn; ref[o + 4] = hy / hn; ref[o + 5] = hz / hn;
        refT[i] = m.ms;
      }
      self.postMessage({ type: "state", ms: m.ms, seq: m.seq, pos, vel, alive, culled }, [pos.buffer, vel.buffer, alive.buffer]);
    };
  }
  const workerSrc = $("satellite-src").textContent + "\n;(" + workerMain.toString() + ")();";
  const worker = new Worker(URL.createObjectURL(new Blob([workerSrc], { type: "text/javascript" })));
  const prop = { ready: false, busy: false, seq: 0, stateMs: NaN, have: false, latency: 120, sentAt: 0, dirty: false,
    culled: 0, mask: null };

  // Which sky tiles the camera sees: sample each tile at two shell radii, keep the samples
  // inside the view (with a margin) and not behind the Earth, then widen by the distance an
  // object travels before the next update so nothing pops in at the edges.
  const cull = { on: true, tiles: false };
  const tileMask = new Uint8Array(TILE_RA * TILE_DEC);
  const tileSeen = new Uint8Array(TILE_RA * TILE_DEC);
  const projC = new THREE.Matrix4();
  function visibleTiles() {
    projC.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse).multiply(eci.matrixWorld);
    const e = projC.elements, cam = camera.position, R2 = (RE * KM) ** 2;
    const dRA = (2 * Math.PI) / TILE_RA, dDec = Math.PI / TILE_DEC;
    tileSeen.fill(0);
    for (let j = 0; j < TILE_DEC; j++) {
      for (let i = 0; i < TILE_RA; i++) {
        let seen = false;
        for (const rad of [RE + 450, RE + 1600]) {
          for (let a = 0; a <= 2 && !seen; a++) {
            for (let b = 0; b <= 2 && !seen; b++) {
              const ra = (i + a / 2) * dRA, dec = -Math.PI / 2 + (j + b / 2) * dDec;
              const x = rad * Math.cos(dec) * Math.cos(ra), y = rad * Math.cos(dec) * Math.sin(ra), z = rad * Math.sin(dec);
              const cw = e[3] * x + e[7] * y + e[11] * z + e[15];
              if (cw <= 0) continue;
              const nx = (e[0] * x + e[4] * y + e[8] * z + e[12]) / cw, ny = (e[1] * x + e[5] * y + e[9] * z + e[13]) / cw;
              if (Math.abs(nx) > 1.15 || Math.abs(ny) > 1.15) continue;
              // behind the Earth? (the segment camera -> point passes through the sphere)
              const wx = x * KM - cam.x, wy = z * KM - cam.y, wz = -y * KM - cam.z;
              const dd = wx * wx + wy * wy + wz * wz, tc = -(cam.x * wx + cam.y * wy + cam.z * wz) / dd;
              if (tc > 0 && tc < 1) {
                const cx = cam.x + tc * wx, cy = cam.y + tc * wy, cz = cam.z + tc * wz;
                if (cx * cx + cy * cy + cz * cz < R2) continue;
              }
              seen = true;
            }
          }
        }
        tileSeen[j * TILE_RA + i] = seen ? 1 : 0;
      }
    }
    // widen: one tile always, more at high time warp (a LEO object moves about 4° per minute)
    const lead = clock.playing ? (clock.speed * prop.latency) / 1000 : 0;
    const w = 1 + Math.ceil((lead * 360) / 5400 / 15);
    tileMask.fill(0);
    for (let j = 0; j < TILE_DEC; j++) {
      for (let i = 0; i < TILE_RA; i++) {
        if (!tileSeen[j * TILE_RA + i]) continue;
        for (let dj = -w; dj <= w; dj++) {
          const jj = j + dj;
          if (jj < 0 || jj >= TILE_DEC) continue;
          // the polar caps have narrow RA tiles: open the whole ring
          const ring = jj === 0 || jj === TILE_DEC - 1;
          for (let di = ring ? 0 : -w; ring ? di < TILE_RA : di <= w; di++) {
            tileMask[jj * TILE_RA + ((((i + di) % TILE_RA) + TILE_RA) % TILE_RA)] = 1;
          }
        }
      }
    }
    return tileMask;
  }

  function requestState(force) {
    if (!prop.ready) return;
    if (prop.busy) { if (force) prop.dirty = true; return; }
    const ahead = clock.playing ? clock.speed * prop.latency : 0;
    const ms = clock.ms + ahead;
    prop.busy = true;
    prop.sentAt = performance.now();
    // the first state covers everything, so every object gets a reference position
    prop.mask = cull.on && prop.have ? visibleTiles().slice() : null;
    worker.postMessage({ type: "step", ms, jd: jdOf(ms), seq: ++prop.seq, mask: prop.mask });
  }
  worker.onmessage = (e) => {
    const m = e.data;
    if (m.type === "ready") {
      prop.ready = true;
      requestState(true);
      return;
    }
    prop.busy = false;
    prop.latency = 0.7 * prop.latency + 0.3 * (performance.now() - prop.sentAt);
    posAttr.array.set(m.pos); posAttr.needsUpdate = true;
    velAttr.array.set(m.vel); velAttr.needsUpdate = true;
    aliveAttr.array.set(m.alive); aliveAttr.needsUpdate = true;
    prop.stateMs = m.ms;
    prop.culled = m.culled;
    updateCullHud();
    if (!prop.have) {
      prop.have = true;
      const ld = $("loading");
      ld.style.opacity = 0;
      setTimeout(() => ld.remove(), 600);
      updateLayerCounts();
    }
    prop.dirty = false;
    requestState(false);
  };
  worker.postMessage({ type: "init", l1: OBJ.l1, l2: OBJ.l2 });

  function updateCullHud() {
    const el = $("cull");
    if (!cull.on) { el.textContent = `Camera culling off: SGP4 for all ${fmtNum(N)} objects`; updateTileLines(); return; }
    if (!prop.mask) { el.textContent = ""; return; }
    let tiles = 0;
    for (const v of prop.mask) tiles += v;
    el.textContent = `SGP4 for ${fmtNum(N - prop.culled)} of ${fmtNum(N)} objects · ${tiles} of ${TILE_RA * TILE_DEC} sky tiles in view`;
    el.title = "Camera culling: the worker propagates only objects in sky tiles (15° x 15°) the camera can see, plus a margin for motion before the next update.";
    updateTileLines();
  }
  let tileKey = "";
  function updateTileLines() {
    if (!cull.tiles || !cull.on || !prop.mask) { tileLines.visible = false; return; }
    tileLines.visible = true;
    const key = prop.mask.join("");
    if (key === tileKey) return;
    tileKey = key;
    const arr = tileLines.geometry.attributes.position.array;
    const dRA = (2 * Math.PI) / TILE_RA, dDec = Math.PI / TILE_DEC;
    let o = 0;
    const put = (ra, dec) => {
      arr[o++] = TILE_R * Math.cos(dec) * Math.cos(ra); arr[o++] = TILE_R * Math.cos(dec) * Math.sin(ra); arr[o++] = TILE_R * Math.sin(dec);
    };
    for (let j = 0; j < TILE_DEC; j++) {
      for (let i = 0; i < TILE_RA; i++) {
        if (!prop.mask[j * TILE_RA + i]) continue;
        const ra0 = i * dRA, dec0 = -Math.PI / 2 + j * dDec;
        for (let k = 0; k < TILE_SUB; k++) {
          const t0 = k / TILE_SUB, t1 = (k + 1) / TILE_SUB;
          put(ra0 + t0 * dRA, dec0); put(ra0 + t1 * dRA, dec0);                         // lower edge
          put(ra0 + t0 * dRA, dec0 + dDec); put(ra0 + t1 * dRA, dec0 + dDec);           // upper edge
          put(ra0, dec0 + t0 * dDec); put(ra0, dec0 + t1 * dDec);                       // west edge
          put(ra0 + dRA, dec0 + t0 * dDec); put(ra0 + dRA, dec0 + t1 * dDec);           // east edge
        }
      }
    }
    tileLines.geometry.setDrawRange(0, o / 3);
    tileLines.geometry.attributes.position.needsUpdate = true;
  }

  // ------------------------------------------------------------------ //
  // HUD: stats, verification, layers
  // ------------------------------------------------------------------ //
  {
    const stats = [
      [fmtNum(META.objects), "objects"],
      [fmtNum(META.encounters_total), `encounters ≤ ${META.threshold_km} km`],
      [`${+META.hours.toFixed(1)} h`, "forecast window"],
    ];
    if (META.state_vectors) stats.push([`${(META.state_vectors / 1e6).toFixed(1)}M`, `state vectors in ${META.wall_clock_s}s`]);
    $("stats").innerHTML = stats.map(([b, s]) => `<div class="stat"><b>${esc(b)}</b><small>${esc(s)}</small></div>`).join("");
  }
  // Re-propagate the engine's reference sample in the browser.
  setTimeout(() => {
    const ck = D.check;
    let worst = 0, n = 0;
    ck.index.forEach((i, k) => {
      const s = satrecOf(i);
      const r = sat.sgp4(s, (ck.jd - s.jdsatepoch) * 1440);
      if (!r || !r.position) return;
      const p = ck.pos[k];
      worst = Math.max(worst, Math.hypot(r.position.x - p[0], r.position.y - p[1], r.position.z - p[2]));
      n++;
    });
    const el = $("check");
    const m = worst * 1000;
    el.className = n && m < 10 ? "ok" : "bad";
    $("checkText").textContent = n
      ? `Browser SGP4 matches the engine: max Δ ${m < 1 ? m.toFixed(3) : m.toFixed(1)} m over ${n} objects`
      : "Could not verify browser SGP4 against the engine";
    el.title = "Positions computed here with satellite.js, compared with python-sgp4 positions embedded by console.py at the window start.";
  }, 50);

  const layerState = { show: [1, 1, 1, 1], flashes: true, history: false };
  function updateLayerCounts() {
    const counts = [0, 0, 0, 0];
    for (let i = 0; i < N; i++) counts[OBJ.type[i]]++;
    document.querySelectorAll("#layers .count").forEach((c) => {
      const k = +c.dataset.k;
      if (k >= 0) c.textContent = fmtNum(counts[k]);
    });
  }
  $("layers").innerHTML =
    `<div class="lhead"><span>Layers</span><button class="lx" data-lx title="Hide layers (L)" aria-label="Hide layers">×</button></div><div class="lbody">` +
    TYPE_NAMES.map((name, k) => `<label><input type="checkbox" data-layer="${k}" checked><i class="sw t" data-k="${k}" style="background:${TYPE_COLORS[k]}"></i>${name}<span class="count" data-k="${k}"></span></label>`).join("") +
    `<label style="margin-top:4px"><input type="checkbox" data-layer="flashes" checked><i class="sw" style="background:${SEV_COLORS[0]}"></i>Encounter flashes</label>` +
    `<label><input type="checkbox" data-layer="history"><i class="sw" style="background:${SEV_COLORS[1]};opacity:.5"></i>Encounter trail</label>` +
    (OWNERS
      ? `<div class="sep seg" id="colorBy"><span style="font-size:11px;color:var(--muted);align-self:center;margin-right:4px">Colour by</span>` +
        `<button class="btn on" data-c="type">Type</button><button class="btn" data-c="owner">Owner</button></div>` +
        `<div id="ownerLegend" style="display:none">` +
        OWNERS.names.map((nm, k) => `<label style="cursor:default"><i class="sw" style="background:${OWNER_COLORS[k]}"></i>${esc(nm)}<span class="count">${fmtNum(OWNERS.counts[k])}</span></label>`).join("") +
        `</div>`
      : "") +
    `<div class="sep"></div>` +
    (D.countries && D.countries.length ? `<label><input type="checkbox" data-layer="countries" checked>Country names</label>` : "") +
    (window.Boids ? `<label title="Payloads steer around predicted close approaches on their altitude shell (what-if, not flight dynamics)"><input type="checkbox" data-layer="boids"><i class="sw" style="background:${COLOR_BURN}"></i>Avoidance layer (boids)</label>` : "") +
    `<label title="Propagate only objects in sky tiles the camera can see"><input type="checkbox" data-layer="cull" checked>Camera culling</label>` +
    `<label><input type="checkbox" data-layer="tiles">Show sky tiles</label></div>`;
  updateLayerCounts();
  // × collapses the card to a small "Layers +" tab; clicking the tab (or L) brings it back
  function setLayersOpen(open) {
    const card = $("layers"), x = card.querySelector("[data-lx]");
    card.classList.toggle("collapsed", !open);
    x.textContent = open ? "×" : "+";
    x.title = open ? "Hide layers (L)" : "Show layers (L)";
    x.setAttribute("aria-label", x.title.replace(" (L)", ""));
  }
  $("layers").addEventListener("click", (e) => {
    const collapsed = $("layers").classList.contains("collapsed");
    if (collapsed || e.target.closest("[data-lx]")) setLayersOpen(collapsed);
  });
  $("layers").addEventListener("change", (e) => {
    const l = e.target.dataset.layer;
    if (l === "flashes") layerState.flashes = e.target.checked;
    else if (l === "history") layerState.history = e.target.checked;
    else if (l === "cull") { cull.on = e.target.checked; updateCullHud(); requestState(true); }
    else if (l === "tiles") { cull.tiles = e.target.checked; updateTileLines(); }
    else if (l === "boids") setBoids(e.target.checked);
    else if (l === "countries") countryNames.on = e.target.checked;
    else layerState.show[+l] = e.target.checked ? 1 : 0;
    objMat.uniforms.show.value.fromArray(layerState.show);
    evMat.uniforms.flashes.value = layerState.flashes ? 1 : 0;
    evMat.uniforms.history.value = layerState.history ? 1 : 0;
  });
  $("layers").addEventListener("click", (e) => {
    const b = e.target.closest("#colorBy .btn");
    if (!b) return;
    const owner = b.dataset.c === "owner";
    objMat.uniforms.byOwner.value = owner ? 1 : 0;
    document.querySelectorAll("#colorBy .btn").forEach((x) => x.classList.toggle("on", x === b));
    $("ownerLegend").style.display = owner ? "block" : "none";
    // type swatches go neutral while points are coloured by owner, so no colour means two things
    document.querySelectorAll("#layers i.sw.t").forEach((sw) => (sw.style.background = owner ? "var(--faint)" : TYPE_COLORS[+sw.dataset.k]));
  });

  // ------------------------------------------------------------------ //
  // Filters, sorting, event list
  // ------------------------------------------------------------------ //
  const filt = { q: "", miss: maxMiss, debris: false, fast: false, upcoming: false, sort: "miss", dir: 1, object: null };
  let filtered = [];
  const nameKey = AL.n1.map((_, k) => `${OBJ.name[evA[k]]} ${OBJ.name[evB[k]]} ${AL.n1[k]} ${AL.n2[k]}`.toLowerCase());

  function sliderToMiss(v) { return maxMiss * Math.pow(v / 100, 2); }
  function updateMissLabel() { $("missVal").textContent = fmtKm(filt.miss); }

  function applyFilters() {
    const nowS = (clock.ms - START) / 1000;
    const q = filt.q.trim().toLowerCase();
    const match = evGeo.getAttribute("match");
    filtered = [];
    for (let k = 0; k < M; k++) {
      let ok = AL.miss[k] <= filt.miss + 1e-9;
      if (ok && filt.debris) ok = OBJ.type[evA[k]] === 2 || OBJ.type[evB[k]] === 2;
      if (ok && filt.fast) ok = AL.vrel[k] > 10;
      if (ok && filt.object != null) ok = evA[k] === filt.object || evB[k] === filt.object;
      else if (ok && q) ok = nameKey[k].includes(q);
      match.array[k] = ok ? 1 : 0;
      if (ok && filt.upcoming) ok = AL.t[k] >= nowS;
      if (ok) filtered.push(k);
    }
    match.needsUpdate = true;
    const s = filt.sort, d = filt.dir;
    const key = s === "t" ? AL.t : s === "vrel" ? AL.vrel : s === "miss" ? AL.miss : null;
    if (key) filtered.sort((a, b) => d * (key[a] - key[b]) || AL.miss[a] - AL.miss[b]);
    else filtered.sort((a, b) => d * OBJ.name[evA[a]].localeCompare(OBJ.name[evA[b]]));
    document.querySelectorAll("#listHead span").forEach((sp) => sp.classList.toggle("sorted", sp.dataset.sort === s));
    renderList();
    drawTimelineBase();
  }

  const LIST_CAP = 400;
  function renderList() {
    const rows = filtered.slice(0, LIST_CAP).map((k) => {
      const sel = state.sel && state.sel.kind === "event" && state.sel.k === k ? " sel" : "";
      const c = SEV_COLORS[evSev[k]];
      return `<div class="ev${sel}" data-k="${k}">
        <span class="t">${fmtShort(START + AL.t[k] * 1000).replace(" ", "<br>")}</span>
        <span class="names"><div>${esc(OBJ.name[evA[k]])}</div><div>${esc(OBJ.name[evB[k]])}</div></span>
        <span class="m" style="color:${c}">${AL.miss[k] < 1 ? AL.miss[k].toFixed(3) : AL.miss[k].toFixed(2)}</span>
        <span class="v">${AL.vrel[k] == null ? "—" : AL.vrel[k].toFixed(1)}</span></div>`;
    });
    $("list").innerHTML = rows.join("") || `<div style="padding:16px 14px;color:var(--muted)">No encounters match.</div>`;
    const ob = filt.object != null ? ` involving ${OBJ.name[filt.object]}` : "";
    $("listFoot").textContent = filtered.length > LIST_CAP
      ? `Showing ${LIST_CAP} of ${fmtNum(filtered.length)} encounters${ob} — narrow the filters to see more`
      : `${fmtNum(filtered.length)} encounter${filtered.length === 1 ? "" : "s"}${ob}` +
        (META.encounters_total > M ? ` · closest ${fmtNum(M)} of ${fmtNum(META.encounters_total)} loaded` : "");
  }
  $("list").addEventListener("click", (e) => { const r = e.target.closest(".ev"); if (r) selectEvent(+r.dataset.k); });
  $("listHead").addEventListener("click", (e) => {
    const s = e.target.dataset.sort;
    if (!s) return;
    if (filt.sort === s) filt.dir = -filt.dir;
    else { filt.sort = s; filt.dir = s === "vrel" ? -1 : 1; }
    applyFilters();
  });

  $("miss").addEventListener("input", (e) => { filt.miss = sliderToMiss(+e.target.value); updateMissLabel(); applyFilters(); });
  $("fDebris").addEventListener("change", (e) => { filt.debris = e.target.checked; applyFilters(); });
  $("fFast").addEventListener("change", (e) => { filt.fast = e.target.checked; applyFilters(); });
  $("fUpcoming").addEventListener("change", (e) => { filt.upcoming = e.target.checked; applyFilters(); });

  // Search: filters the list, Enter jumps to the best-matching object.
  let searchTimer;
  $("search").addEventListener("input", (e) => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      filt.q = e.target.value;
      if (filt.object != null) { filt.object = null; }
      applyFilters();
    }, 120);
  });
  $("search").addEventListener("keydown", (e) => {
    if (e.key !== "Enter") return;
    const q = e.target.value.trim().toLowerCase();
    if (!q) return;
    let best = -1;
    const asNum = /^\d+$/.test(q) ? +q : null;
    if (asNum != null && byNorad.has(asNum)) best = byNorad.get(asNum);
    else for (let i = 0; i < N; i++) if (OBJ.name[i].toLowerCase().includes(q)) { best = i; if (OBJ.name[i].toLowerCase() === q) break; }
    if (best >= 0) selectObject(best);
  });

  // ------------------------------------------------------------------ //
  // Selection
  // ------------------------------------------------------------------ //
  const state = { sel: null, a: -1, b: -1, orbitMs: NaN, curve: null, pausedAtTca: false, av: null };

  function selectEvent(k) {
    const a = evA[k], b = evB[k];
    state.sel = { kind: "event", k };
    state.a = a; state.b = b;
    state.pausedAtTca = false;
    filt.object = null;
    const tca = START + AL.t[k] * 1000;
    setTime(tca - 90e3);
    setSpeed(10);
    setPlaying(true);
    view.follow = true;
    $("follow").classList.add("on");
    flyTo(null, 1.4);
    state.orbitMs = NaN;
    computeCurve(k);
    setupAvoidance(k);
    renderDetail();
    renderList();
    drawTimelineBase();
  }

  function selectObject(i) {
    state.sel = { kind: "object", i };
    state.av = null;
    hideBurn();
    state.a = i; state.b = -1;
    state.curve = null;
    filt.object = i;
    view.follow = true;
    $("follow").classList.add("on");
    flyTo(null, 4.5);
    state.orbitMs = NaN;
    applyFilters();
    renderDetail();
  }

  function clearSelection() {
    state.sel = null; state.a = state.b = -1; state.curve = null;
    filt.object = null;
    view.follow = false;
    $("follow").classList.remove("on");
    orbitA.visible = orbitB.visible = link.visible = hiPoints.visible = false;
    state.av = null;
    hideBurn();
    $("tags").innerHTML = "";
    $("detail").classList.remove("show");
    objMat.uniforms.dim.value = 1;
    applyFilters();
  }
  $("clear").addEventListener("click", clearSelection);
  $("reset").addEventListener("click", () => { view.follow = false; $("follow").classList.remove("on"); flyTo(new THREE.Vector3(), 26); });
  $("follow").addEventListener("click", () => {
    if (state.a < 0) return;
    view.follow = !view.follow;
    $("follow").classList.toggle("on", view.follow);
  });

  // Range vs time around TCA, from browser SGP4, plus a refined minimum.
  function computeCurve(k) {
    const a = evA[k], b = evB[k];
    const tca = START + AL.t[k] * 1000;
    const W = 600e3, n = 241;
    const ts = [], rs = [];
    let bi = 0;
    for (let j = 0; j < n; j++) {
      const t = tca - W + (2 * W * j) / (n - 1);
      const r = separation(a, b, t);
      ts.push(t); rs.push(r);
      if (!(rs[bi] <= r)) bi = j;
    }
    // Golden-section refinement of the minimum to ~1 ms.
    let lo = ts[Math.max(0, bi - 1)], hi = ts[Math.min(n - 1, bi + 1)];
    const g = (Math.sqrt(5) - 1) / 2;
    let c = hi - g * (hi - lo), d = lo + g * (hi - lo);
    let fc = separation(a, b, c), fd = separation(a, b, d);
    for (let it = 0; it < 60 && hi - lo > 1; it++) {
      if (fc < fd) { hi = d; d = c; fd = fc; c = hi - g * (hi - lo); fc = separation(a, b, c); }
      else { lo = c; c = d; fc = fd; d = lo + g * (hi - lo); fd = separation(a, b, d); }
    }
    const tMin = (lo + hi) / 2;
    state.curve = { ts, rs, tca, tMin, rMin: separation(a, b, tMin), W };
  }

  function objCard(i, cls) {
    const types = ["Payload", "Rocket body", "Debris", "Other"];
    return `<div class="obj ${cls}"><div class="nm" title="${esc(OBJ.name[i])}">${esc(OBJ.name[i])}</div>
      <div class="sub">#${OBJ.norad[i]} · ${types[OBJ.type[i]]}</div>
      <div class="sub">${OBJ.perigee[i]}–${OBJ.apogee[i]} km · ${periodMin(i).toFixed(1)} min</div></div>`;
  }

  function renderDetail() {
    const el = $("detail");
    el.classList.add("show");
    const s = state.sel;
    if (s.kind === "event") {
      const k = s.k, cv = state.curve;
      $("detailTitle").textContent = "Encounter";
      $("detailBody").innerHTML = `<div class="pair">${objCard(evA[k], "a")}${objCard(evB[k], "b")}</div>
        <div class="kv">
          <div><small>Miss</small><b style="color:${SEV_COLORS[evSev[k]]}">${fmtKm(AL.miss[k])}</b></div>
          <div><small>Rel. speed</small><b>${AL.vrel[k] == null ? "—" : AL.vrel[k].toFixed(2) + " km/s"}</b></div>
          <div><small>Altitude</small><b>${AL.alt[k] == null ? "—" : AL.alt[k].toFixed(0) + " km"}</b></div>
        </div>
        <div class="kv" style="grid-template-columns:1fr 1fr">
          <div><small>TCA (UTC)</small><b style="font-size:12px">${fmtUTC(START + AL.t[k] * 1000)}</b></div>
          <div><small>Separation now</small><b id="liveRange">—</b></div>
        </div>` + (AL.pc && AL.pc[k] != null ? `
        <div class="kv" style="grid-template-columns:1fr 1fr">
          <div title="2D probability of collision, assuming 1 km position error (1σ) per object: public TLEs carry no covariance"><small>Pc (σ = 1 km)</small><b>${fmtPc(AL.pc[k])}</b></div>
          <div title="The highest Pc over any isotropic position error: the worst case when the covariance is unknown. It is 1 when the miss distance is inside the combined hard-body radius."><small>Max Pc over σ</small><b>${fmtPc(AL.pcmax[k])}</b></div>
        </div>` : "");
      $("rangeChart").style.display = "block";
      $("avoid").style.display = "block";
      const dm = cv && isFinite(cv.rMin) ? Math.abs(cv.rMin - AL.miss[k]) * 1000 : NaN;
      $("detailNote").innerHTML = cv && isFinite(cv.rMin)
        ? `Browser SGP4 closest approach: <b class="mono">${fmtKm(cv.rMin)}</b> at TCA ${fmtDur((cv.tMin - cv.tca) / 1000)} — ` +
          (AL.refined[k] ? `engine (refined) agrees to ${dm < 1 ? dm.toFixed(2) : dm.toFixed(0)} m.` : `engine estimate is unrefined (linear-motion screen).`)
        : "One of these objects could not be propagated in the browser.";
    } else {
      const i = s.i;
      const n = filtered.length;
      $("detailTitle").textContent = "Object";
      $("detailBody").innerHTML = `<div class="pair" style="grid-template-columns:1fr">${objCard(i, "a")}</div>
        <div class="kv" style="grid-template-columns:1fr 1fr">
          <div><small>Altitude now</small><b id="liveRange">—</b></div>
          <div><small>Encounters</small><b>${fmtNum(n)}</b></div>
        </div>`;
      $("rangeChart").style.display = "none";
      $("avoid").style.display = "none";
      $("detailNote").textContent = n ? "Pick one of its encounters below to fly to it." : "No screened encounters for this object in the window.";
    }
    drawRangeChart();
    if (s.kind === "event") renderAvoidance();
  }

  function drawRangeChart() {
    const cv = state.curve;
    const c = $("rangeChart");
    if (!cv || c.style.display === "none") return;
    const dpr = window.devicePixelRatio || 1;
    const w = c.clientWidth, h = c.clientHeight;
    if (!w) return;
    if (c.width !== w * dpr) { c.width = w * dpr; c.height = h * dpr; }
    const g = c.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const L = 40, R = 8, T = 8, B = 18;
    const finite = cv.rs.filter(isFinite);
    if (!finite.length) return;
    const av = state.av, res = av && av.show && av.res;
    const burnRs = res ? cv.ts.map((_, j) => av.enc.rangeAt(j, res)) : null;
    const extra = burnRs ? burnRs.concat([av.target]) : [];
    const lo = Math.log10(Math.max(0.005, Math.min(cv.rMin || Infinity, ...finite) * 0.6));
    const hi = Math.log10(Math.max(...finite, ...extra) * 1.2);
    const X = (t) => L + ((t - (cv.tca - cv.W)) / (2 * cv.W)) * (w - L - R);
    const Y = (r) => T + (1 - (Math.log10(Math.max(r, 1e-6)) - lo) / (hi - lo)) * (h - T - B);
    g.font = "10px " + cssColor("--mono");
    g.fillStyle = cssColor("--faint");
    g.strokeStyle = "rgba(120,160,210,0.12)";
    g.lineWidth = 1;
    for (let e = Math.ceil(lo); e <= Math.floor(hi); e++) {
      const y = Y(Math.pow(10, e));
      g.beginPath(); g.moveTo(L, y); g.lineTo(w - R, y); g.stroke();
      g.textAlign = "right"; g.textBaseline = "middle";
      g.fillText(e >= 0 ? `${Math.pow(10, e)} km` : `${Math.pow(10, e + 3)} m`, L - 4, y);
    }
    g.textAlign = "center"; g.textBaseline = "alphabetic";
    for (const m of [-10, -5, 0, 5, 10]) g.fillText(m === 0 ? "TCA" : `${m > 0 ? "+" : ""}${m}m`, X(cv.tca + m * 60e3), h - 4);
    // engine miss distance
    const k = state.sel.k;
    g.setLineDash([3, 3]);
    g.strokeStyle = SEV_COLORS[evSev[k]];
    g.beginPath(); g.moveTo(L, Y(AL.miss[k])); g.lineTo(w - R, Y(AL.miss[k])); g.stroke();
    g.setLineDash([]);
    // curve
    g.strokeStyle = cssColor("--accent");
    g.lineWidth = 1.6;
    g.beginPath();
    let started = false;
    cv.ts.forEach((t, j) => {
      const r = j === cv.ts.indexOf(cv.ts.reduce((a, b) => (Math.abs(b - cv.tMin) < Math.abs(a - cv.tMin) ? b : a))) ? Math.min(cv.rs[j], cv.rMin) : cv.rs[j];
      if (!isFinite(r)) return;
      started ? g.lineTo(X(t), Y(r)) : g.moveTo(X(t), Y(r));
      started = true;
    });
    g.stroke();
    // post-burn curve and target
    if (burnRs) {
      g.setLineDash([2, 4]);
      g.strokeStyle = COLOR_BURN;
      g.lineWidth = 1;
      g.beginPath(); g.moveTo(L, Y(av.target)); g.lineTo(w - R, Y(av.target)); g.stroke();
      g.setLineDash([]);
      g.lineWidth = 1.6;
      g.beginPath();
      burnRs.forEach((r, j) => (j ? g.lineTo(X(cv.ts[j]), Y(r)) : g.moveTo(X(cv.ts[j]), Y(r))));
      g.stroke();
    }
    // clock cursor
    if (clock.ms >= cv.tca - cv.W && clock.ms <= cv.tca + cv.W) {
      const r = separation(state.a, state.b, clock.ms);
      g.strokeStyle = "rgba(255,255,255,0.5)";
      g.lineWidth = 1;
      g.beginPath(); g.moveTo(X(clock.ms), T); g.lineTo(X(clock.ms), h - B); g.stroke();
      if (isFinite(r)) {
        g.fillStyle = "#fff";
        g.beginPath(); g.arc(X(clock.ms), Y(r), 3, 0, Math.PI * 2); g.fill();
      }
    }
  }

  // Orbits and highlight markers for the current selection
  const tmpV = new THREE.Vector3(), tmpW = new THREE.Vector3();
  function updateOrbit(line, i, ms) {
    const P = periodMin(i) * 60e3;
    const arr = line.geometry.attributes.position.array;
    let last = null;
    for (let j = 0; j <= 360; j++) {
      const st = stateAt(i, ms + (P * j) / 360);
      const p = st ? st.position : last;
      if (!p) continue;
      arr[j * 3] = p.x; arr[j * 3 + 1] = p.y; arr[j * 3 + 2] = p.z;
      last = p;
    }
    line.geometry.attributes.position.needsUpdate = true;
    line.visible = true;
  }

  function tagHTML(i, color, sub) {
    return `<div class="tag" style="color:${color};border:1px solid ${color}55">${esc(OBJ.name[i])}${sub ? ` <span style="color:var(--muted)">${sub}</span>` : ""}</div>`;
  }

  function updateSelection() {
    if (state.a < 0) return;
    const sa = stateAt(state.a, clock.ms);
    const sb = state.b >= 0 ? stateAt(state.b, clock.ms) : null;
    const hp = hiGeo.attributes.position.array;
    if (sa) hp.set([sa.position.x, sa.position.y, sa.position.z], 0);
    if (sb) hp.set([sb.position.x, sb.position.y, sb.position.z], 3);
    else if (sa) hp.set([sa.position.x, sa.position.y, sa.position.z], 3);
    hiGeo.attributes.position.needsUpdate = true;
    hiGeo.setDrawRange(0, state.b >= 0 ? 2 : 1);
    hiPoints.visible = !!sa;
    objMat.uniforms.dim.value = 0.55;

    const P = periodMin(state.a) * 60e3;
    if (!(Math.abs(clock.ms - state.orbitMs) < P / 40)) {
      updateOrbit(orbitA, state.a, clock.ms);
      if (state.b >= 0) updateOrbit(orbitB, state.b, clock.ms); else orbitB.visible = false;
      state.orbitMs = clock.ms;
    }

    let range = NaN;
    if (sa && sb) {
      const p = sa.position, q = sb.position;
      range = Math.hypot(p.x - q.x, p.y - q.y, p.z - q.z);
      link.geometry.attributes.position.array.set([p.x, p.y, p.z, q.x, q.y, q.z]);
      link.geometry.attributes.position.needsUpdate = true;
      link.computeLineDistances();
      link.visible = range < 3000;
    } else link.visible = false;

    const burnRange = updateBurn(sa, sb);

    const live = $("liveRange");
    if (live) {
      if (state.b >= 0) live.innerHTML = (isFinite(range) ? fmtKm(range) : "—") +
        (isFinite(burnRange) ? ` <span style="color:${COLOR_BURN}">→ ${fmtKm(burnRange)}</span>` : "");
      else live.textContent = sa ? `${(Math.hypot(sa.position.x, sa.position.y, sa.position.z) - RE).toFixed(0)} km` : "decayed";
    }

    // Follow: keep the camera centred on the object, or the pair midpoint.
    if (view.follow && sa) {
      const p = sb ? { x: (sa.position.x + sb.position.x) / 2, y: (sa.position.y + sb.position.y) / 2, z: (sa.position.z + sb.position.z) / 2 } : sa.position;
      eciToWorld(p, tmpV);
      if (view.fly) view.fly.toT = tmpV.clone();
      else view.target.copy(tmpV);
    }

    // Labels
    const tags = [], placed = [];
    const w = stage.clientWidth, h = stage.clientHeight;
    const ghost = state.ghost ? { position: { x: state.ghost[0], y: state.ghost[1], z: state.ghost[2] } } : null;
    [[sa, state.a, COLOR_A, ""], [sb, state.b, COLOR_B, ""], [ghost, state.av && state.av.mover, COLOR_BURN, "after burn"]].forEach(([s, i, col, sub]) => {
      if (!s || i == null || i < 0) return;
      eciToWorld(s.position, tmpW).project(camera);
      if (tmpW.z > 1) return;
      const x = ((tmpW.x + 1) / 2) * w;
      let y = ((1 - tmpW.y) / 2) * h;
      // Stack labels that would overlap (the pair is metres apart at TCA).
      while (placed.some(([px, py]) => Math.abs(px - x) < 160 && Math.abs(py - y) < 18)) y += 20;
      placed.push([x, y]);
      tags.push(`<div style="position:absolute;left:${x}px;top:${y}px">${tagHTML(i, col, sub)}</div>`);
    });
    $("tags").innerHTML = tags.join("");

    // Pause exactly at TCA the first time playback crosses it.
    if (state.sel.kind === "event" && state.curve && !state.pausedAtTca && clock.playing && clock.speed <= 60) {
      const t = state.curve.tMin;
      if (lastMs < t && clock.ms >= t) {
        clock.ms = t;
        setPlaying(false);
        state.pausedAtTca = true;
        requestState(true);
      }
    }
  }

  // ------------------------------------------------------------------ //
  // Avoidance planner (physics in avoidance.js)
  // ------------------------------------------------------------------ //
  const DV_MAX = 2; // m/s at the top of the slider
  const sliderToDv = (v) => (v <= 0 ? 0 : 1e-4 * Math.pow(DV_MAX / 1e-4, v / 1000));
  const dvToSlider = (dv) => (dv <= 0 ? 0 : Math.max(1, Math.min(1000, Math.round((1000 * Math.log(dv / 1e-4)) / Math.log(DV_MAX / 1e-4)))));
  const fmtDv = (dv) => (dv == null ? "—" : dv === 0 ? "0" : dv < 0.01 ? `${(dv * 1000).toFixed(2)} mm/s` : dv < 1 ? `${(dv * 100).toFixed(2)} cm/s` : `${dv.toFixed(2)} m/s`);
  const fmtLead = (orbits, ms) => `${orbits === 0.5 ? "½" : orbits} orbit${orbits > 1 ? "s" : ""} (${fmtDur(ms / 1000).slice(1)})`;
  $("avDir").innerHTML = AV.DIRECTIONS.map((d, i) => `<option value="${i}">${d.label}</option>`).join("");

  function setupAvoidance(k) {
    const a = evA[k], b = evB[k];
    // Default to the object that can maneuver: a payload, preferring A.
    const side = OBJ.type[a] === 0 || OBJ.type[b] !== 0 ? "a" : "b";
    $("avMover").innerHTML = [["a", a, "A"], ["b", b, "B"]]
      .map(([v, i, l]) => `<option value="${v}"${v === side ? " selected" : ""}>${l}: ${esc(OBJ.name[i])}</option>`).join("");
    state.av = { k, side, show: $("avShow").checked, target: +$("avTarget").value };
    buildEncounter();
  }

  function buildEncounter() {
    const av = state.av, k = av.k;
    av.mover = av.side === "a" ? evA[k] : evB[k];
    av.other = av.side === "a" ? evB[k] : evA[k];
    av.enc = new AV.Encounter({
      mover: (ms) => stateAt(av.mover, ms),
      other: (ms) => stateAt(av.other, ms),
      tca: START + AL.t[k] * 1000,
    });
    const P = periodMin(av.mover) * 60e3;
    av.leads = LEAD_ORBITS.map((o) => ({ orbits: o, ms: o * P }));
    $("avLead").innerHTML = av.leads.map((l, i) => `<option value="${i}">${fmtLead(l.orbits, l.ms)}</option>`).join("");
    runPlan();
  }

  function runPlan() {
    const av = state.av;
    av.rows = null; av.res = null;
    if (!av.enc.ok) { renderAvoidance(); return; }
    av.rows = av.enc.plan(av.target, av.leads.map((l) => l.ms), DV_MAX);
    // Default: the two-orbit plan, else the earliest reachable one.
    let pick = av.rows.findIndex((r, i) => LEAD_ORBITS[i] === 2 && r.dv != null);
    if (pick < 0) pick = av.rows.findIndex((r) => r.dv != null);
    if (av.enc.nominal.miss >= av.target || pick < 0) {
      av.burn = { leadMs: av.leads[2].ms, dir: 1, dv: 0 };
      av.res = av.enc.evaluate(av.burn);
    } else usePlanRow(pick, true);
    syncBurnControls();
    renderAvoidance();
  }

  function usePlanRow(i, quiet) {
    const av = state.av, r = av.rows[i];
    if (!r || r.dv == null) return;
    av.burn = { leadMs: r.leadMs, dir: r.dir, dv: r.dv };
    av.res = r.result;
    av.pathFor = null;
    if (!quiet) { syncBurnControls(); renderAvoidance(); }
  }

  function syncBurnControls() {
    const av = state.av;
    $("avDir").value = av.burn.dir;
    $("avLead").value = Math.max(0, av.leads.findIndex((l) => Math.abs(l.ms - av.burn.leadMs) < 1));
    $("avDv").value = dvToSlider(av.burn.dv);
    $("avDvVal").textContent = fmtDv(av.burn.dv);
  }

  function manualBurn() {
    const av = state.av;
    if (!av || !av.enc.ok) return;
    av.burn = { leadMs: av.leads[+$("avLead").value].ms, dir: +$("avDir").value, dv: sliderToDv(+$("avDv").value) };
    $("avDvVal").textContent = fmtDv(av.burn.dv);
    av.res = av.enc.evaluate(av.burn);
    av.pathFor = null;
    renderAvoidance();
  }

  function renderAvoidance() {
    const av = state.av;
    if (!av) return;
    const enc = av.enc, P = av.leads;
    if (!enc.ok) {
      $("avTable").innerHTML = "";
      $("avSummary").innerHTML = `<span class="warn">One of these objects cannot be propagated around TCA, so no maneuver can be planned.</span>`;
      $("planeChart").style.display = "none";
      return;
    }
    $("planeChart").style.display = "block";
    const nom = enc.nominal.miss;
    const above = nom >= av.target;
    const head = `<tr><th>Lead</th><th>Cheapest burn</th><th class="r">Δv</th><th class="r">New miss</th></tr>`;
    $("avTable").innerHTML = above
      ? `<tr><td style="color:var(--muted);font-family:var(--sans)">Already ${fmtKm(nom)} apart, above the ${fmtKm(av.target)} target: no burn needed.</td></tr>`
      : head + av.rows.map((r, i) => {
          const on = av.res && av.burn.dv > 0 && Math.abs(r.leadMs - av.burn.leadMs) < 1 && r.dir === av.burn.dir && Math.abs(r.dv - av.burn.dv) < 1e-9;
          return r.dv == null
            ? `<tr><td>${fmtLead(P[i].orbits, P[i].ms)}</td><td colspan="3" style="color:var(--faint)">over ${DV_MAX} m/s</td></tr>`
            : `<tr class="pick${on ? " on" : ""}" data-i="${i}"><td>${fmtLead(P[i].orbits, P[i].ms)}</td><td>${AV.DIRECTIONS[r.dir].label}</td><td class="r">${fmtDv(r.dv)}</td><td class="r" style="color:${COLOR_BURN}">${fmtKm(r.result.miss)}</td></tr>`;
        }).join("");

    const res = av.res, b = av.burn;
    const notes = [];
    const mt = OBJ.type[av.mover];
    if (mt !== 0) notes.push(`<span class="warn">${esc(OBJ.name[av.mover])} is ${mt === 2 ? "debris" : mt === 1 ? "a rocket body" : "not a payload"} and cannot maneuver; shown for illustration.</span>`);
    if (res && b.dv > 0) {
      const ok = res.miss >= av.target;
      notes.unshift(
        `Burn <b>${fmtDv(b.dv)} ${AV.DIRECTIONS[b.dir].label.toLowerCase()}</b> on <b style="color:${av.side === "a" ? COLOR_A : COLOR_B}">${esc(OBJ.name[av.mover])}</b> ` +
        `at <b>${fmtUTC(res.tb).slice(11)}</b> UTC (TCA ${fmtDur((res.tb - enc.tca) / 1000)})` +
        (res.tb < START ? ` <span class="warn">before the forecast window opens</span>` : "") + `.<br>` +
        `Miss <b>${fmtKm(nom)}</b> → <b class="${ok ? "ok" : "warn"}">${fmtKm(res.miss)}</b>` +
        `, closest approach shifts ${fmtDur((res.ms - enc.nominal.ms) / 1000)}` +
        (res.edge ? ` <span class="warn">(beyond ±10 min: miss is a lower bound)</span>` : "") + "."
      );
    } else if (!above) notes.unshift(`Pick a plan above, or set a burn by hand.`);
    $("avSummary").innerHTML = notes.join("<br>");
    $("avFoot").textContent = "Single impulsive burn. Post-burn path from SGP4 plus a two-body + J2 differential integration. " +
      "Not screened against the rest of the catalog; no covariance or collision probability.";
    drawPlaneChart();
    drawRangeChart();
    drawTimelineBase();
  }

  // Encounter plane: the plane perpendicular to the relative velocity, centred
  // on the non-maneuvering object. Each closest approach is one point in it.
  function drawPlaneChart() {
    const av = state.av, c = $("planeChart");
    if (!av || !av.enc.ok || c.style.display === "none") return;
    const dpr = window.devicePixelRatio || 1;
    const w = c.clientWidth, h = c.clientHeight;
    if (!w) return;
    if (c.width !== w * dpr) { c.width = w * dpr; c.height = h * dpr; }
    const g = c.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const enc = av.enc;
    const p0 = enc.planeCoords(enc.nominal.vec);
    const p1 = av.res && av.burn.dv > 0 ? enc.planeCoords(av.res.vec) : null;
    if (!p0) return;
    const ext = Math.max(av.target, Math.hypot(...p0), p1 ? Math.hypot(...p1) : 0) * 1.25;
    const cx = w / 2, cy = h / 2 + 6, sc = (Math.min(w, h - 24) / 2) / ext;
    const P = (q) => [cx + q[1] * sc, cy - q[0] * sc]; // x (radial) up, y across
    g.font = "10px " + cssColor("--mono");
    g.strokeStyle = "rgba(120,160,210,0.18)";
    g.lineWidth = 1;
    g.beginPath(); g.moveTo(cx - ext * sc, cy); g.lineTo(cx + ext * sc, cy); g.moveTo(cx, cy - ext * sc); g.lineTo(cx, cy + ext * sc); g.stroke();
    g.fillStyle = cssColor("--faint");
    g.textAlign = "left"; g.textBaseline = "top";
    g.fillText("Encounter plane, centred on " + OBJ.name[av.other].slice(0, 22), 0, 0);
    g.textAlign = "center"; g.fillText("radial", cx, cy - ext * sc - 1 < 14 ? 14 : cy - ext * sc - 1);
    g.textAlign = "right"; g.textBaseline = "bottom"; g.fillText("cross ›", w, cy - 2);
    // target circle
    g.setLineDash([3, 4]);
    g.strokeStyle = COLOR_BURN;
    g.beginPath(); g.arc(cx, cy, av.target * sc, 0, Math.PI * 2); g.stroke();
    g.setLineDash([]);
    g.fillStyle = COLOR_BURN; g.textAlign = "left"; g.textBaseline = "middle";
    g.fillText(fmtKm(av.target), cx + av.target * sc * 0.72 + 3, cy - av.target * sc * 0.72);
    // other object
    g.fillStyle = av.side === "a" ? COLOR_B : COLOR_A;
    g.beginPath(); g.arc(cx, cy, 3.5, 0, Math.PI * 2); g.fill();
    // nominal and post-burn miss points
    const [x0, y0] = P(p0);
    if (p1) {
      const [x1, y1] = P(p1);
      g.strokeStyle = "rgba(255,255,255,0.55)";
      g.setLineDash([2, 3]);
      g.beginPath(); g.moveTo(x0, y0); g.lineTo(x1, y1); g.stroke();
      g.setLineDash([]);
      g.fillStyle = COLOR_BURN;
      g.beginPath(); g.arc(x1, y1, 4.5, 0, Math.PI * 2); g.fill();
    }
    g.fillStyle = SEV_COLORS[evSev[av.k]];
    g.beginPath(); g.arc(x0, y0, 4.5, 0, Math.PI * 2); g.fill();
    g.fillStyle = cssColor("--muted"); g.textAlign = "left"; g.textBaseline = "bottom";
    g.fillText(`${(enc.frame.speed).toFixed(1)} km/s into the page`, 0, h);
  }

  function hideBurn() { burnPoints.visible = burnPath.visible = burnLink.visible = false; state.ghost = null; }

  // Post-burn position, path and link in 3D; returns the post-burn range now.
  function updateBurn(sa, sb) {
    const av = state.av, res = av && av.show && av.res && av.burn.dv > 0 ? av.res : null;
    if (!res) { hideBurn(); return NaN; }
    const bs = res.burnState.position;
    const pa = burnGeo.attributes.position.array;
    pa.set([bs.x, bs.y, bs.z], 3);
    if (av.pathFor !== res) {
      const arr = burnPath.geometry.attributes.position.array;
      const span = res.steps * res.step;
      const n = Math.min(BURN_PATH_MAX, Math.max(2, Math.ceil(span / 30e3) + 1));
      let m = 0;
      for (let j = 0; j < n; j++) {
        const t = res.tb + (span * j) / (n - 1), st = stateAt(av.mover, t), o = AV.offsetAt(res, t);
        if (!st || !o) continue;
        arr[m * 3] = st.position.x + o[0]; arr[m * 3 + 1] = st.position.y + o[1]; arr[m * 3 + 2] = st.position.z + o[2];
        m++;
      }
      burnPath.geometry.setDrawRange(0, m);
      burnPath.geometry.attributes.position.needsUpdate = true;
      av.pathFor = res;
    }
    burnPath.visible = true;
    const ms = av.side === "a" ? sa : sb, os = av.side === "a" ? sb : sa;
    const o = clock.ms >= res.tb ? AV.offsetAt(res, clock.ms) : null;
    let range = NaN;
    if (ms && o) {
      const g = [ms.position.x + o[0], ms.position.y + o[1], ms.position.z + o[2]];
      pa.set(g, 0);
      state.ghost = g;
      burnGeo.setDrawRange(0, 2);
      if (os) {
        const q = os.position;
        range = Math.hypot(g[0] - q.x, g[1] - q.y, g[2] - q.z);
        burnLink.geometry.attributes.position.array.set([...g, q.x, q.y, q.z]);
        burnLink.geometry.attributes.position.needsUpdate = true;
        burnLink.computeLineDistances();
        burnLink.visible = range < 3000;
      }
    } else {
      pa.set([bs.x, bs.y, bs.z], 0); // only the burn point
      state.ghost = null;
      burnGeo.setDrawRange(1, 1);
      burnLink.visible = false;
    }
    burnGeo.attributes.position.needsUpdate = true;
    burnPoints.visible = true;
    return range;
  }

  $("avMover").addEventListener("change", (e) => { if (state.av) { state.av.side = e.target.value; buildEncounter(); } });
  $("avTarget").addEventListener("change", (e) => { if (state.av) { state.av.target = +e.target.value; runPlan(); } });
  $("avDir").addEventListener("change", manualBurn);
  $("avLead").addEventListener("change", manualBurn);
  $("avDv").addEventListener("input", manualBurn);
  $("avTable").addEventListener("click", (e) => { const r = e.target.closest("tr.pick"); if (r) usePlanRow(+r.dataset.i); });
  $("avShow").addEventListener("change", (e) => {
    if (!state.av) return;
    state.av.show = e.target.checked;
    drawRangeChart(); drawTimelineBase();
  });
  $("avBurn").addEventListener("click", () => {
    const res = state.av && state.av.res;
    if (!res || !(state.av.burn.dv > 0)) return;
    state.pausedAtTca = false;
    setTime(Math.max(START, res.tb - 60e3));
    setSpeed(60);
    setPlaying(true);
    view.follow = true; $("follow").classList.add("on");
    flyTo(null, 1.4);
  });
  $("avClose").addEventListener("click", () => {
    const av = state.av;
    if (!av) return;
    const t = av.res && av.burn.dv > 0 ? av.res.ms : av.enc.nominal.ms;
    const miss = Math.max(av.enc.nominal.miss, av.res ? av.res.miss : 0);
    state.pausedAtTca = false;
    setTime(t - 20e3);
    setSpeed(1);
    setPlaying(true);
    view.follow = true; $("follow").classList.add("on");
    flyTo(null, Math.min(1.4, Math.max(0.012, miss * 6 * KM)));
  });

  // ------------------------------------------------------------------ //
  // Picking (hover + click)
  // ------------------------------------------------------------------ //
  const tooltip = $("tooltip");
  let pickQueued = null, overCanvas = false;
  function queuePick(e) {
    overCanvas = true;
    if (pickQueued) { pickQueued.e = e; return; }
    pickQueued = { e };
    // skip the delayed pick if the pointer has left the globe meanwhile (onto a card, say),
    // or the label would reappear after pointerleave hid it and stay there
    setTimeout(() => { const ev = pickQueued.e; pickQueued = null; if (overCanvas) hover(ev); }, 40);
  }
  const projM = new THREE.Matrix4();
  function pick(clientX, clientY) {
    const rect = canvas.getBoundingClientRect();
    const mx = clientX - rect.left, my = clientY - rect.top;
    const w = rect.width, h = rect.height;
    projM.multiplyMatrices(camera.projectionMatrix, camera.matrixWorldInverse).multiply(eci.matrixWorld);
    const e = projM.elements;
    const cam = camera.position;
    const R2 = (RE * KM * 0.995) ** 2;
    const occluded = (wx, wy, wz) => {
      const dx = wx - cam.x, dy = wy - cam.y, dz = wz - cam.z;
      const dd = dx * dx + dy * dy + dz * dz;
      const tc = -(cam.x * dx + cam.y * dy + cam.z * dz) / dd;
      if (tc <= 0 || tc >= 1) return false;
      const cx = cam.x + tc * dx, cy = cam.y + tc * dy, cz = cam.z + tc * dz;
      return cx * cx + cy * cy + cz * cz < R2;
    };
    const screen = (x, y, z) => {
      const cw = e[3] * x + e[7] * y + e[11] * z + e[15];
      if (cw <= 0) return null;
      return [((e[0] * x + e[4] * y + e[8] * z + e[12]) / cw + 1) * 0.5 * w, (1 - (e[1] * x + e[5] * y + e[9] * z + e[13]) / cw) * 0.5 * h];
    };
    let best = null, bestD = 9 * 9;
    // Encounter flashes first: they are the point of the page.
    const nowS = (clock.ms - START) / 1000, win = evMat.uniforms.win.value;
    const match = evGeo.attributes.match.array;
    if (layerState.flashes || layerState.history) {
      for (let k = 0; k < M; k++) {
        if (!match[k]) continue;
        const dt = Math.abs(nowS - AL.t[k]);
        const vis = (layerState.flashes && dt < win * 0.8) || (layerState.history && nowS >= AL.t[k]);
        if (!vis) continue;
        const s = screen(AL.x[k], AL.y[k], AL.z[k]);
        if (!s) continue;
        const d = (s[0] - mx) ** 2 + (s[1] - my) ** 2;
        if (d < bestD * 1.5 && !occluded(AL.x[k] * KM, AL.z[k] * KM, -AL.y[k] * KM)) { best = { kind: "event", k }; bestD = d / 1.5; }
      }
    }
    if (!prop.have) return best;
    const P = posAttr.array, V = velAttr.array, A = aliveAttr.array;
    const dt = (clock.ms - prop.stateMs) / 1000;
    for (let i = 0; i < N; i++) {
      if (!A[i] || !layerState.show[OBJ.type[i]]) continue;
      let x = P[i * 3], y = P[i * 3 + 1], z = P[i * 3 + 2];
      const r = Math.sqrt(x * x + y * y + z * z), g = -0.5 * MU / (r * r * r) * dt * dt;
      x += V[i * 3] * dt + g * x; y += V[i * 3 + 1] * dt + g * y; z += V[i * 3 + 2] * dt + g * z;
      const s = screen(x, y, z);
      if (!s) continue;
      const d = (s[0] - mx) ** 2 + (s[1] - my) ** 2;
      if (d < bestD && !occluded(x * KM, z * KM, -y * KM)) { bestD = d; best = { kind: "object", i, alt: r - RE }; }
    }
    return best;
  }
  const TYPE_LABEL = ["Payload", "Rocket body", "Debris", "Other"];
  function hover(e) {
    const p = pick(e.clientX, e.clientY);
    if (!p) { tooltip.style.display = "none"; canvas.style.cursor = ""; return; }
    const rect = stage.getBoundingClientRect();
    if (p.kind === "object") {
      const own = OWNERS && OBJ.owner[p.i] < OWNERS.codes.length - 1 ? ` · ${esc(OWNERS.names[OBJ.owner[p.i]])}` : "";
      tooltip.innerHTML = `<b>${esc(OBJ.name[p.i])}</b><div class="t">#${OBJ.norad[p.i]} · ${TYPE_LABEL[OBJ.type[p.i]]} · ${p.alt.toFixed(0)} km${own}</div>`;
    } else {
      const k = p.k;
      tooltip.innerHTML = `<b style="color:${SEV_COLORS[evSev[k]]}">${fmtKm(AL.miss[k])} encounter</b><div>${esc(OBJ.name[evA[k]])} × ${esc(OBJ.name[evB[k]])}</div><div class="t">${fmtUTC(START + AL.t[k] * 1000)} UTC · ${AL.vrel[k] == null ? "" : AL.vrel[k].toFixed(1) + " km/s"}</div>`;
    }
    tooltip.style.display = "block";
    const x = e.clientX - rect.left + 14, y = e.clientY - rect.top + 14;
    tooltip.style.left = Math.min(x, rect.width - tooltip.offsetWidth - 8) + "px";
    tooltip.style.top = Math.min(y, rect.height - tooltip.offsetHeight - 8) + "px";
    canvas.style.cursor = "pointer";
  }
  function clickPick(e) {
    const p = pick(e.clientX, e.clientY);
    if (!p) return;
    tooltip.style.display = "none";
    if (p.kind === "object") selectObject(p.i);
    else selectEvent(p.k);
  }

  // ------------------------------------------------------------------ //
  // Timeline
  // ------------------------------------------------------------------ //
  const tl = $("timeline");
  const tlBase = document.createElement("canvas");
  function drawTimelineBase() {
    const dpr = window.devicePixelRatio || 1;
    const w = tl.clientWidth, h = tl.clientHeight;
    if (!w) return;
    tl.width = tlBase.width = w * dpr;
    tl.height = tlBase.height = h * dpr;
    const g = tlBase.getContext("2d");
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    g.clearRect(0, 0, w, h);
    const axisH = 14, top = 4, H = h - axisH - top;
    const nb = Math.max(24, Math.floor(w / 3));
    const bins = new Float32Array(nb), crit = new Uint8Array(nb);
    for (const k of filtered) {
      const b = Math.min(nb - 1, Math.floor((AL.t[k] * 1000 / SPAN) * nb));
      if (b < 0) continue;
      bins[b]++;
      if (evSev[k] === 0) crit[b] = 1;
    }
    const peak = Math.max(1, ...bins);
    const bw = w / nb;
    for (let b = 0; b < nb; b++) {
      if (!bins[b]) continue;
      const bh = Math.max(2, (Math.log1p(bins[b]) / Math.log1p(peak)) * H);
      g.fillStyle = crit[b] ? "rgba(255,77,79,0.85)" : "rgba(92,200,255,0.55)";
      g.fillRect(b * bw + 0.5, top + H - bh, Math.max(1, bw - 1), bh);
    }
    // axis: day boundaries and 6 h ticks
    g.font = "10px " + cssColor("--mono");
    g.textBaseline = "alphabetic";
    const hourMs = 3600e3;
    const step = SPAN > 48 * hourMs ? 6 * hourMs : SPAN > 12 * hourMs ? 3 * hourMs : hourMs;
    for (let t = Math.ceil(START / step) * step; t <= END; t += step) {
      const x = ((t - START) / SPAN) * w;
      const d = new Date(t);
      const midnight = d.getUTCHours() === 0;
      g.fillStyle = midnight ? "rgba(140,170,210,0.5)" : "rgba(140,170,210,0.2)";
      g.fillRect(x, top, 1, H + 3);
      g.fillStyle = midnight ? cssColor("--muted") : cssColor("--faint");
      g.textAlign = x < 30 ? "left" : "center";
      g.fillText(midnight ? `${pad(d.getUTCDate())}/${pad(d.getUTCMonth() + 1)}` : `${pad(d.getUTCHours())}h`, x, h - 2);
    }
    g.strokeStyle = "rgba(120,160,210,0.25)";
    g.beginPath(); g.moveTo(0, top + H + 0.5); g.lineTo(w, top + H + 0.5); g.stroke();
  }
  function drawTimeline() {
    const g = tl.getContext("2d");
    const dpr = window.devicePixelRatio || 1;
    const w = tl.width / dpr, h = tl.height / dpr;
    g.setTransform(1, 0, 0, 1, 0, 0);
    g.clearRect(0, 0, tl.width, tl.height);
    g.drawImage(tlBase, 0, 0);
    g.setTransform(dpr, 0, 0, dpr, 0, 0);
    if (state.sel && state.sel.kind === "event") {
      const x = (AL.t[state.sel.k] * 1000 / SPAN) * w;
      g.fillStyle = COLOR_B;
      g.beginPath(); g.moveTo(x - 5, 0); g.lineTo(x + 5, 0); g.lineTo(x, 7); g.fill();
      const res = state.av && state.av.show && state.av.res;
      if (res && res.tb >= START) {
        const xb = ((res.tb - START) / SPAN) * w;
        g.fillStyle = COLOR_BURN;
        g.beginPath(); g.moveTo(xb, 0); g.lineTo(xb + 4, 4); g.lineTo(xb, 8); g.lineTo(xb - 4, 4); g.fill();
      }
    }
    const x = ((clock.ms - START) / SPAN) * w;
    g.fillStyle = "#fff";
    g.fillRect(x - 1, 0, 2, h - 14);
    if (tlHover != null) {
      g.fillStyle = "rgba(255,255,255,0.35)";
      g.fillRect(tlHover - 0.5, 0, 1, h - 14);
      g.font = "10px " + cssColor("--mono");
      g.fillStyle = cssColor("--text");
      const label = fmtShort(START + (tlHover / w) * SPAN);
      g.textAlign = tlHover > w - 60 ? "right" : "left";
      g.fillText(label, tlHover + (tlHover > w - 60 ? -4 : 4), 10);
    }
  }
  let tlDrag = false, tlHover = null;
  const tlTime = (e) => START + ((e.clientX - tl.getBoundingClientRect().left) / tl.clientWidth) * SPAN;
  tl.addEventListener("pointerdown", (e) => { tlDrag = true; tl.setPointerCapture(e.pointerId); setTime(tlTime(e)); state.pausedAtTca = true; });
  tl.addEventListener("pointermove", (e) => {
    tlHover = e.clientX - tl.getBoundingClientRect().left;
    if (tlDrag) setTime(tlTime(e));
  });
  tl.addEventListener("pointerup", () => { tlDrag = false; if (filt.upcoming) applyFilters(); });
  tl.addEventListener("pointerleave", () => (tlHover = null));

  // ------------------------------------------------------------------ //
  // Avoidance layer (web/boids.js, the same model as analysis/boids): a behavioural what-if.
  // Near-circular objects become agents on the sphere of their 25 km shell, started from
  // their SGP4 state at the clock; payloads steer around predicted close approaches, debris
  // and rocket bodies do not. Steering payloads light up. The layer runs on its own clock and
  // restarts from SGP4 when the main clock jumps (timeline scrub) or runs too far ahead.
  // ------------------------------------------------------------------ //
  const BD = window.Boids;
  const FLOCKS = ["STARLINK", "ONEWEB", "KUIPER", "QIANFAN", "HULIANWANG"]; // as analysis/boids/run_boids.py
  const BOIDS_WARMUP_S = 120;
  const boids = { on: false, worker: null, busy: false, ready: false, n: 0, ms: NaN, gen: 0, warmS: 0,
    simS: 0, passes: 0, episodes: 0, now: 0, restarts: 0 };
  // The model steps about 100 ms per 10 s for ~24,000 agents, so it runs in a worker of its own.
  function boidsWorkerMain() {
    const B = self.Boids;
    let st = null, ms = 0, gen = 0;
    self.onmessage = (e) => {
      const m = e.data;
      if (m.type === "init") {
        st = B.createState(m.input);
        ms = m.ms;
        gen = m.gen;
        self.postMessage({ type: "ready", n: st.n, ms, gen });
        return;
      }
      const dt = B.DEFAULTS.dt_s, t0 = performance.now();
      let passes = 0, episodes = 0, steps = 0, now = 0;
      while (ms + dt * 1000 <= m.target && performance.now() - t0 < 250) {   // reply at least 4 times a second
        const r = B.step(st, dt);
        ms += dt * 1000;
        passes += r.closePasses.length;
        episodes += r.newManoeuvres;
        now = r.manoeuvring;
        steps++;
      }
      const active = st.active.slice();
      self.postMessage({ type: "state", ms, steps, passes, episodes, now, active, gen }, [active.buffer]);
    };
  }
  function boidsInput() {
    // near-circular objects as agents on their 25 km shell, from SGP4 at the clock (as analysis/boids)
    const prm = BD.DEFAULTS;
    const idx = [], pos = [], vel = [], radius = [], shell = [], steer = [], group = [], speed = [];
    for (let i = 0; i < N; i++) {
      const peri = OBJ.perigee[i], apo = OBJ.apogee[i];
      if (!(satrecOf(i).ecco < prm.ecc_max || apo - peri < prm.dq_max_km)) continue;
      const sv = stateAt(i, clock.ms);
      if (!sv) continue;
      const mean = (peri + apo) / 2, k = Math.floor(mean / prm.shell_km), R = RE + (k + 0.5) * prm.shell_km;
      idx.push(i);
      pos.push(sv.position.x, sv.position.y, sv.position.z);
      vel.push(sv.velocity.x, sv.velocity.y, sv.velocity.z);
      radius.push(R); shell.push(k);
      speed.push(R * Math.sqrt(MU / (RE + mean) ** 3));        // keeps the object's own period on the shell sphere
      const pay = OBJ.type[i] === 0;
      steer.push(pay ? 1 : 0);
      group.push(pay ? FLOCKS.findIndex((p) => OBJ.name[i].startsWith(p)) : -1);
    }
    boids.idx = Int32Array.from(idx);
    return { pos: Float64Array.from(pos), vel: Float64Array.from(vel), radius: Float64Array.from(radius),
      shell: Int32Array.from(shell), steer: Uint8Array.from(steer), group: Int32Array.from(group), speed: Float64Array.from(speed) };
  }
  function boidsStart() {
    if (!boids.worker) {
      const src = $("boids-src").textContent + "\n;(" + boidsWorkerMain.toString() + ")();";
      boids.worker = new Worker(URL.createObjectURL(new Blob([src], { type: "text/javascript" })));
      boids.worker.onmessage = boidsMessage;
    }
    boids.ready = false;
    boids.busy = true;
    boids.ms = clock.ms;
    boids.restarts++;
    boids.warmS = 0;
    boidAttr.array.fill(0);
    boidAttr.needsUpdate = true;
    boids.worker.postMessage({ type: "init", input: boidsInput(), ms: clock.ms, gen: ++boids.gen });
  }
  function boidsMessage(e) {
    const m = e.data;
    if (m.gen !== boids.gen) return;   // a reply from before the last restart
    boids.busy = false;
    if (!boids.on) return;
    if (m.type === "ready") { boids.ready = true; boids.n = m.n; boids.ms = m.ms; return; }
    boids.ms = m.ms;
    // skip the start-up transient, as analysis/boids does (agents start on top of each other's shell)
    const warm = boids.warmS >= BOIDS_WARMUP_S;
    if (warm) {
      boids.simS += m.steps * BD.DEFAULTS.dt_s;
      boids.passes += m.passes;
      boids.episodes += m.episodes;
    } else boids.warmS += m.steps * BD.DEFAULTS.dt_s;
    boids.now = m.now;
    // steering now = 1; fades over two simulated minutes afterwards
    const A = boidAttr.array, ix = boids.idx, fade = (m.steps * BD.DEFAULTS.dt_s) / 120;
    for (let a = 0; a < ix.length; a++) A[ix[a]] = m.active[a] ? 1 : Math.max(0, A[ix[a]] - fade);
    boidAttr.needsUpdate = true;
  }
  function boidsTick() {
    if (!boids.on || boids.busy) return;
    const lag = clock.ms - boids.ms;
    // a scrub backwards, or too far behind to catch up: restart from SGP4 at the clock
    if (!boids.ready || lag < -BD.DEFAULTS.dt_s * 1000 || lag > 900e3) { boidsStart(); return; }
    if (lag >= BD.DEFAULTS.dt_s * 1000) { boids.busy = true; boids.worker.postMessage({ type: "advance", target: clock.ms }); }
  }
  function boidsHud() {
    const el = $("boidsHud");
    if (!boids.on) { el.textContent = ""; return; }
    if (!boids.ready) { el.textContent = "Avoidance layer: starting agents from SGP4…"; return; }
    if (boids.warmS < BOIDS_WARMUP_S && !boids.simS) { el.textContent = `Avoidance layer: ${fmtNum(boids.n)} agents, warming up (first ${BOIDS_WARMUP_S / 60} simulated minutes not counted)…`; return; }
    const min = boids.simS / 60;
    el.textContent = `Avoidance layer: ${fmtNum(boids.n)} agents, ${fmtNum(boids.now)} payloads steering now · in ` +
      `${min < 120 ? min.toFixed(0) + " min" : (min / 60).toFixed(1) + " h"} simulated: ${fmtNum(boids.passes)} close passes < 1 km, ` +
      `${fmtNum(boids.episodes)} manoeuvres` + (boids.restarts > 1 ? ` · restarted ${boids.restarts - 1}× to follow the clock` : "");
    el.title = "Behavioural what-if (analysis/boids): agents move on the sphere of their 25 km shell; payloads steer, debris and rocket bodies do not. " +
      "Counts restart with the layer. It keeps up to about 60× real time; faster, it restarts from SGP4 every 15 simulated minutes.";
  }
  function setBoids(on) {
    boids.on = on && !!BD && !!$("boids-src");
    objMat.uniforms.boidsOn.value = boids.on ? 1 : 0;
    boids.simS = boids.passes = boids.episodes = boids.now = 0;
    boids.restarts = 0;
    boids.ready = false;
    boids.busy = false;
    boids.gen++;                       // drop replies still in flight
    if (boids.on) { boidsHud(); setTimeout(boidsTick, 30); } else boidsHud();
  }

  // ------------------------------------------------------------------ //
  // Dashboard (web/dashboard.js)
  // ------------------------------------------------------------------ //
  const dashEl = $("dash");
  const dashOpen = () => dashEl.classList.contains("show");
  function setDash(on) {
    dashEl.classList.toggle("show", on);
    $("dashBtn").classList.toggle("on", on);
    if (on && window.Dashboard) window.Dashboard.render(dashEl, D);
  }
  $("dashBtn").addEventListener("click", () => setDash(!dashOpen()));
  dashEl.addEventListener("click", (e) => { if (e.target.id === "dashClose") setDash(false); });

  // ------------------------------------------------------------------ //
  // Keyboard
  // ------------------------------------------------------------------ //
  window.addEventListener("keydown", (e) => {
    if (e.target.tagName === "INPUT" || e.target.tagName === "SELECT") return;
    if (e.key === "d" || e.key === "D") { setDash(!dashOpen()); return; }
    if (e.key === "Escape" && dashOpen()) { setDash(false); return; }
    if (e.code === "Space") { e.preventDefault(); setPlaying(!clock.playing); }
    else if (e.key === "Escape") { clearSelection(); flyTo(new THREE.Vector3(), 26); }
    else if (e.key === "f" || e.key === "F") $("follow").click();
    else if (e.key === "l" || e.key === "L") setLayersOpen($("layers").classList.contains("collapsed"));
    else if (e.key === "ArrowRight") setTime(clock.ms + (e.shiftKey ? 600e3 : 60e3));
    else if (e.key === "ArrowLeft") setTime(clock.ms - (e.shiftKey ? 600e3 : 60e3));
    else if (e.key === "." || e.key === ">") setSpeed(SPEEDS[Math.min(SPEEDS.length - 1, SPEEDS.indexOf(clock.speed) + 1)]);
    else if (e.key === "," || e.key === "<") setSpeed(SPEEDS[Math.max(0, SPEEDS.indexOf(clock.speed) - 1)]);
  });

  // ------------------------------------------------------------------ //
  // Frame loop
  // ------------------------------------------------------------------ //
  function sunEci(jd) {
    const n = jd - 2451545.0, rad = Math.PI / 180;
    const L = (280.46 + 0.9856474 * n) * rad, g = (357.528 + 0.9856003 * n) * rad;
    const lam = L + (1.915 * Math.sin(g) + 0.02 * Math.sin(2 * g)) * rad;
    const eps = (23.439 - 4e-7 * n) * rad;
    return { x: Math.cos(lam), y: Math.cos(eps) * Math.sin(lam), z: Math.sin(eps) * Math.sin(lam) };
  }

  function resize() {
    const w = stage.clientWidth, h = stage.clientHeight;
    renderer.setSize(w, h, false);
    camera.aspect = w / Math.max(1, h);
    camera.updateProjectionMatrix();
    drawTimelineBase();
    drawRangeChart();
    drawPlaneChart();
    if (dashOpen() && window.Dashboard) window.Dashboard.render(dashEl, D);
  }

  // N and S labels at the ends of the rotation axis (hidden behind the Earth or off screen)
  const poleEls = [$("poleN"), $("poleS")], poleV = new THREE.Vector3();
  function updatePoles() {
    const w = stage.clientWidth, h = stage.clientHeight, cam = camera.position, R2 = (RE * KM) ** 2;
    [1, -1].forEach((sgn, k) => {
      const el = poleEls[k];
      poleV.set(0, sgn * (POLE_LEN + 350) * KM, 0); // ECI z is world y
      const dx = poleV.x - cam.x, dy = poleV.y - cam.y, dz = poleV.z - cam.z, dd = dx * dx + dy * dy + dz * dz;
      const tc = -(cam.x * dx + cam.y * dy + cam.z * dz) / dd;
      let hidden = false;
      if (tc > 0 && tc < 1) {
        const cx = cam.x + tc * dx, cy = cam.y + tc * dy, cz = cam.z + tc * dz;
        hidden = cx * cx + cy * cy + cz * cz < R2;
      }
      poleV.project(camera);
      if (hidden || poleV.z > 1 || Math.abs(poleV.x) > 1 || Math.abs(poleV.y) > 1) { el.style.display = "none"; return; }
      el.style.display = "block";
      el.style.left = ((poleV.x + 1) / 2) * w + "px";
      el.style.top = ((1 - poleV.y) / 2) * h + "px";
    });
  }
  // Country names (D.countries: [name, lon, lat, area km²], largest first). Each frame a label shows when its
  // point faces the camera, the country is big enough on screen for the text, and no larger country's label
  // is already there, so more names appear as you zoom in.
  const countryNames = { on: true };
  const CN = (D.countries || []).map(([name, lon, lat, area]) => {
    const el = document.createElement("span");
    el.textContent = name.toUpperCase();
    $("countryNames").appendChild(el);
    const rl = (lon * Math.PI) / 180, rb = (lat * Math.PI) / 180;
    // Earth-fixed frame of the globe mesh: pole on local +z, longitude 0 on +x
    const local = new THREE.Vector3(Math.cos(rb) * Math.cos(rl), Math.cos(rb) * Math.sin(rl), Math.sin(rb)).multiplyScalar(RE);
    return { el, local, rkm: Math.sqrt(area / Math.PI), w: 0, h: 0, shown: false };
  });
  const cnV = new THREE.Vector3(), cnRects = [];
  function hideCountry(c) { if (c.shown) { c.el.style.display = "none"; c.shown = false; } }
  function updateCountryNames() {
    if (!CN.length) return;
    if (!countryNames.on || dashOpen()) { CN.forEach(hideCountry); return; }
    const w = stage.clientWidth, h = stage.clientHeight, cam = camera.position;
    const pxPerUnit = h / (2 * Math.tan((camera.fov * Math.PI) / 360));
    earth.updateMatrixWorld();
    cnRects.length = 0;
    for (const c of CN) {
      cnV.copy(c.local);
      earth.localToWorld(cnV);
      const dx = cam.x - cnV.x, dy = cam.y - cnV.y, dz = cam.z - cnV.z, dist = Math.hypot(dx, dy, dz);
      const facing = (cnV.x * dx + cnV.y * dy + cnV.z * dz) / (cnV.length() * dist); // cos of the view angle
      if (facing < 0.15) { hideCountry(c); continue; }
      if (!c.w) { c.el.style.display = "block"; c.w = c.el.offsetWidth; c.h = c.el.offsetHeight; c.shown = true; }
      // on-screen width of the country, foreshortened towards the limb
      const rpx = ((c.rkm * KM) / dist) * pxPerUnit * Math.sqrt(facing);
      if (2.6 * rpx < c.w) { hideCountry(c); continue; }
      cnV.project(camera);
      const x = ((cnV.x + 1) / 2) * w - c.w / 2, y = ((1 - cnV.y) / 2) * h - c.h / 2;
      if (cnV.z > 1 || x < 0 || y < 0 || x + c.w > w || y + c.h > h) { hideCountry(c); continue; }
      const r = [x - 4, y - 2, x + c.w + 4, y + c.h + 2];
      if (cnRects.some((q) => r[0] < q[2] && r[2] > q[0] && r[1] < q[3] && r[3] > q[1])) { hideCountry(c); continue; }
      cnRects.push(r);
      if (!c.shown) { c.el.style.display = "block"; c.shown = true; }
      c.el.style.transform = `translate(${x.toFixed(1)}px,${y.toFixed(1)}px)`;
      c.el.style.opacity = Math.min(1, (facing - 0.15) / 0.25).toFixed(2); // fade out towards the limb
    }
  }
  new ResizeObserver(resize).observe(stage);
  new ResizeObserver(() => drawTimelineBase()).observe(tl);

  let lastWall = performance.now(), lastMs = clock.ms, chartTick = 0, upcomingTick = 0, boidsHudTick = 0;
  function frame(now) {
    const dWall = Math.min(0.1, (now - lastWall) / 1000);
    lastWall = now;
    lastMs = clock.ms;
    if (clock.playing && !tlDrag) {
      clock.ms += dWall * 1000 * clock.speed;
      if (clock.ms >= END) { clock.ms = END; setPlaying(false); }
    }
    const jd = jdOf(clock.ms);

    // Earth rotation and lighting
    earth.rotation.z = sat.gstime(jd);
    const s = sunEci(jd);
    eciToWorld(s, sunWorld).normalize();

    // Catalog extrapolation from the last worker state
    const dt = prop.have ? (clock.ms - prop.stateMs) / 1000 : 0;
    objMat.uniforms.dt.value = dt;
    objMat.uniforms.fade.value = prop.have && Math.abs(dt) < 1500 ? 1 : 0;
    if (state.a < 0) objMat.uniforms.dim.value = 1;
    evMat.uniforms.now.value = (clock.ms - START) / 1000;
    evMat.uniforms.win.value = Math.max(45, clock.speed * 1.6);

    updateSelection();
    boidsTick();
    if (boids.on && now - boidsHudTick > 500) { boidsHud(); boidsHudTick = now; }

    // Camera
    if (view.fly) {
      const f = view.fly, x = Math.min(1, (now - f.t0) / f.ms), k = ease(x);
      if (f.toT) view.target.lerpVectors(f.fromT, f.toT, k);
      if (f.toR != null) view.r = f.fromR + (f.toR - f.fromR) * k;
      if (x >= 1) view.fly = null;
    }
    applyCamera();
    updatePoles();
    updateCountryNames();

    // HUD
    $("clock").textContent = fmtUTC(clock.ms) + " UTC";
    const elapsed = (clock.ms - START) / 3600e3;
    let sub = `T+${elapsed.toFixed(2)} h of ${+META.hours.toFixed(1)} h`;
    if (state.sel && state.sel.kind === "event") sub += ` · TCA ${fmtDur((clock.ms - (START + AL.t[state.sel.k] * 1000)) / 1000)}`;
    $("clockSub").textContent = sub;
    drawTimeline();
    if (state.curve && now - chartTick > 100) { drawRangeChart(); chartTick = now; }
    if (filt.upcoming && clock.playing && now - upcomingTick > 2000) { applyFilters(); upcomingTick = now; }

    if (!dashOpen()) renderer.render(scene, camera); // the dashboard covers the view
    requestAnimationFrame(frame);
  }

  // ------------------------------------------------------------------ //
  // Boot
  // ------------------------------------------------------------------ //
  $("miss").value = 100;
  updateMissLabel();
  setSpeed(clock.speed);
  setPlaying(true);
  resize();
  applyFilters();
  requestAnimationFrame(frame);
})();
