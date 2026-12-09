/* Sentinel Console dashboard: the analysis results next to the 3D view.
 *
 * Reads window.SENTINEL.dash (built by console.py --from-db):
 *   forecast   2028 forecast (population history + trends, close approaches per day)
 *   shells     objects and encounters per 25 km altitude shell for this run
 *   validation checks from pipeline/pg/03_validation.sql
 *   pc         collision-probability summary for this run
 *   boids      avoidance-layer results, today vs 2028
 * Charts are SVG (crisp at any size, native hover titles). Colours: categorical slots
 * 1-3 of the validated dark palette; status colours always carry an icon and a label.
 */
(function (root) {
  "use strict";

  const C = { s1: "#338ced", s2: "#e76624", s3: "#00a888", text: "#dbe6f5", muted: "#8295b0", faint: "#5a6c86",
    grid: "rgba(120,160,210,0.14)", good: "#0aac23", warning: "#fbb315", critical: "#dc3c3d", info: "#8295b0" };
  const STATUS = { PASS: ["✓", C.good], WARN: ["!", C.warning], FAIL: ["✕", C.critical], INFO: ["i", C.info] };
  const esc = (s) => String(s).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const num = (v, d = 0) => (v == null || !isFinite(v) ? "—" : Number(v).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }));
  const kfmt = (v) => (Math.abs(v) >= 1000 ? `${+(v / 1000).toFixed(v >= 10000 ? 0 : 1)}k` : `${+v.toFixed(1)}`);
  const SUP = { "-": "⁻", 0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹" };
  const sci = (v) => {
    if (v == null) return "—";
    if (v === 0) return "0";
    const [m, e] = v.toExponential(1).split("e");
    return `${m} × 10${String(+e).replace(/./g, (c) => SUP[c])}`;
  };
  const key = (color, label, dash) => `<span style="display:inline-flex;align-items:center;gap:5px;margin-right:10px;color:${C.text}">` +
    `<svg width="18" height="6"><line x1="0" x2="18" y1="3" y2="3" stroke="${color}" stroke-width="2"${dash ? ' stroke-dasharray="4 3"' : ""}/></svg>${label}</span>`;

  function niceMax(v) {
    if (!(v > 0)) return 1;
    const p = Math.pow(10, Math.floor(Math.log10(v))), f = v / p;
    return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 2.5 ? 2.5 : f <= 5 ? 5 : 10) * p;
  }
  // Bar with a 4 px rounded data end, square at the baseline.
  function barPath(x, y, w, h, horizontal) {
    const r = Math.max(0, Math.min(4, (horizontal ? h : w) / 2, horizontal ? w : h));
    if (horizontal) return `M${x},${y}h${w - r}a${r},${r} 0 0 1 ${r},${r}v${h - 2 * r}a${r},${r} 0 0 1 ${-r},${r}h${-(w - r)}z`;
    return `M${x},${y + h}v${-(h - r)}a${r},${r} 0 0 1 ${r},${-r}h${w - 2 * r}a${r},${r} 0 0 1 ${r},${r}v${h - r}z`;
  }
  const svg = (w, h, body, label) => `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(label)}">${body}</svg>`;
  const txt = (x, y, s, o = {}) => `<text x="${x}" y="${y}" fill="${o.fill || C.muted}" font-size="${o.size || 10.5}" text-anchor="${o.anchor || "start"}"${o.weight ? ` font-weight="${o.weight}"` : ""} font-family="ui-monospace,Consolas,monospace">${esc(s)}</text>`;

  // ---------------------------------------------------------------- //
  function populationChart(f, W) {
    const H = 210, L = 46, R = 92, T = 12, B = 22;
    const hist = f.history, proj = f.projection;
    const tOf = (ym) => { const [y, m] = ym.split("-").map(Number); return y + (m - 0.5) / 12; };
    const t0 = tOf(hist.date[0]), t1 = tOf(proj.date[proj.date.length - 1]);
    const ymax = niceMax(Math.max(...hist.total, ...proj.exponential));
    const X = (t) => L + ((t - t0) / (t1 - t0)) * (W - L - R), Y = (v) => T + (1 - v / ymax) * (H - T - B);
    let b = "";
    for (let k = 0; k <= 4; k++) {
      const v = (ymax * k) / 4, y = Y(v);
      b += `<line x1="${L}" x2="${W - R}" y1="${y}" y2="${y}" stroke="${C.grid}"/>` + txt(L - 6, y + 3.5, kfmt(v), { anchor: "end" });
    }
    for (let yr = Math.ceil(t0 / 5) * 5; yr <= t1; yr += 5) b += txt(X(yr), H - 6, String(yr), { anchor: "middle" });
    const line = (ds, vs, color, dash, name) => {
      const pts = ds.map((d, i) => `${X(tOf(d)).toFixed(1)},${Y(vs[i]).toFixed(1)}`).join(" ");
      const hits = ds.map((d, i) => (i % 3 === 0 || i === ds.length - 1 ? `<circle cx="${X(tOf(d)).toFixed(1)}" cy="${Y(vs[i]).toFixed(1)}" r="5" fill="transparent"><title>${esc(name)} ${d}: ${num(vs[i])} objects</title></circle>` : "")).join("");
      return `<polyline points="${pts}" fill="none" stroke="${color}" stroke-width="2"${dash ? ` stroke-dasharray="${dash}"` : ""}/>` + hits;
    };
    // start the projections at the last observed month so the lines join
    const lastD = hist.date[hist.date.length - 1], lastV = hist.total[hist.total.length - 1];
    b += line([lastD, ...proj.date], [lastV, ...proj.exponential], C.s3, "5 3", "Exponential trend");
    b += line([lastD, ...proj.date], [lastV, ...proj.linear], C.s2, "5 3", "Linear trend");
    b += line(hist.date, hist.total, C.s1, null, "Catalogued");
    const end = proj.date.length - 1;
    const lab = [[proj.exponential[end], C.s3, "exp."], [proj.linear[end], C.s2, "linear"]];
    let ly = [Y(lab[0][0]), Y(lab[1][0])];
    if (ly[1] - ly[0] < 13) ly[1] = ly[0] + 13;               // keep the two end labels apart
    lab.forEach(([v, c, n], i) => { b += txt(W - R + 6, ly[i] + 3.5, `${num(v)} ${n}`, { fill: C.text }); });
    b += `<circle cx="${X(tOf(lastD))}" cy="${Y(lastV)}" r="3" fill="${C.s1}"/>` + txt(X(tOf(lastD)) - 6, Y(lastV) - 8, `${num(lastV)} today`, { anchor: "end", fill: C.text });
    return svg(W, H, b, "LEO population since 2000 with linear and exponential trends to December 2028");
  }

  function hbars(items, W, label, fmt) {
    const rowH = 24, L = 150, R = 70, H = items.length * rowH + 6;
    const vmax = niceMax(Math.max(...items.map((d) => d.value)));
    let b = "";
    items.forEach((d, i) => {
      const y = 3 + i * rowH, w = Math.max(2, (d.value / vmax) * (W - L - R));
      b += txt(L - 8, y + 14, d.label, { anchor: "end", fill: C.text });
      b += `<path d="${barPath(L, y + 4, w, rowH - 10, true)}" fill="${d.color || C.s1}"><title>${esc(d.label)}: ${esc(fmt(d.value))}${d.note ? " · " + esc(d.note) : ""}</title></path>`;
      b += txt(L + w + 6, y + 14, fmt(d.value) + (d.note ? `  ${d.note}` : ""), { fill: C.text });
    });
    return svg(W, H, b, label);
  }

  function shellChart(s, key, W, color, label, unit) {
    const H = 120, L = 40, R = 8, T = 8, B = 20;
    const n = s.lo_km.length;
    // only the populated part of LEO, so the bars stay readable
    let a = s.objects.findIndex((v) => v > 0), z = n - 1 - [...s.objects].reverse().findIndex((v) => v > 0);
    if (a < 0) { a = 0; z = n - 1; }
    const vals = s[key].slice(a, z + 1), lo = s.lo_km.slice(a, z + 1);
    const vmax = niceMax(Math.max(...vals, 1e-9)), bw = (W - L - R) / vals.length;
    const Y = (v) => T + (1 - v / vmax) * (H - T - B);
    let b = "";
    for (let k = 0; k <= 2; k++) { const v = (vmax * k) / 2; b += `<line x1="${L}" x2="${W - R}" y1="${Y(v)}" y2="${Y(v)}" stroke="${C.grid}"/>` + txt(L - 5, Y(v) + 3.5, kfmt(v), { anchor: "end" }); }
    vals.forEach((v, i) => {
      const x = L + i * bw, h = (H - T - B) - (Y(v) - T);
      if (v > 0) b += `<path d="${barPath(x + 1, Y(v), Math.max(1, bw - 2), h, false)}" fill="${color}"><title>${lo[i]}–${lo[i] + s.width_km} km: ${num(v, v < 10 ? 1 : 0)} ${unit}</title></path>`;
      else b += `<rect x="${x}" y="${T}" width="${bw}" height="${H - T - B}" fill="transparent"><title>${lo[i]}–${lo[i] + s.width_km} km: 0 ${unit}</title></rect>`;
    });
    const step = Math.ceil(vals.length / 8);
    lo.forEach((km, i) => { if (i % step === 0) b += txt(L + i * bw, H - 5, `${km}`, { anchor: "start" }); });
    b += txt(W - R, H - 5, "km", { anchor: "end" });
    return svg(W, H, b, label);
  }

  function chip(status) {
    const [icon, color] = STATUS[status] || STATUS.INFO;
    return `<span class="chip" style="color:${color};border-color:${color}66">${icon} ${esc(status)}</span>`;
  }

  function checkDetail(c) {
    const r = c.rows[0];
    if (!r) return "no rows";
    const skip = new Set(["source", "file_name", "engine_run_id", "snapshot_id", "earlier", "later"]);
    const parts = Object.entries(r).filter(([k]) => !skip.has(k)).slice(0, 4)
      .map(([k, v]) => `${k.replace(/_/g, " ")} ${typeof v === "number" ? num(v, Number.isInteger(v) ? 0 : 2) : v ?? "—"}`);
    return (c.n_rows > 1 ? `${c.n_rows} rows · first: ` : "") + parts.join(" · ");
  }

  // ---------------------------------------------------------------- //
  function render(el, D) {
    const d = D.dash || {}, m = D.meta;
    // chart widths follow the CSS grid: auto-fill columns of at least 380 px, 12 px gaps, 14 px tile padding
    const gw = Math.max(320, (el.clientWidth || 1000) - 36);
    const cols = Math.max(1, Math.floor((gw + 12) / 392));
    const W = Math.floor((gw - 12 * (cols - 1)) / cols - 30), WW = gw - 30;
    const tiles = [];
    const f = d.forecast;
    if (f) {
      const cpd = f.close_approaches_per_day;
      // analyst objects have no launch history; "unknown" is a handful of unassigned payloads
      const groups = Object.keys(f.leo_2028 || {}).filter((g) => g !== "ANALYST" && g !== "UNKNOWN");
      tiles.push(`<div class="tile wide"><h3>2028 forecast: LEO population</h3>
        <div class="sub">Objects in LEO per month, rebuilt from launch and decay dates in the ${esc(f.snapshot)} catalog (analyst objects excluded), then extended to ${esc(f.horizon)} with linear and exponential trends fitted on the last ${f.fit_months} months.</div>
        <div class="sub">${key(C.s1, "catalogued")}${key(C.s2, "linear trend", true)}${key(C.s3, "exponential trend", true)}</div>
        ${populationChart(f, WW)}
        <table class="mini"><tr><th>Group</th><th class="r">Today</th><th class="r">Dec 2028 linear</th><th class="r">Dec 2028 exp.</th><th class="r">Net / year</th></tr>
        ${groups.map((g) => `<tr><td>${esc(g.toLowerCase().replace(/^\w/, (c) => c.toUpperCase()))}</td><td class="r">${num(f.leo_today[g])}</td><td class="r">${num(f.leo_2028[g].linear)}</td><td class="r">${num(f.leo_2028[g].exponential)}</td><td class="r">${f.trend && f.trend[g] ? (f.trend[g].net_per_year > 0 ? "+" : "") + num(f.trend[g].net_per_year) : "—"}</td></tr>`).join("")}</table></div>`);
      tiles.push(`<div class="tile"><h3>Close approaches under 1 km per day</h3>
        <div class="sub">Encounters scale with density in each 25 km shell as density<sup>k</sup>, k = ${num(f.density_exponent.k, 2)} ± ${num(f.density_exponent.k_se, 2)} (fitted on today's run, ${f.density_exponent.shells} shells). Bars use k = 2; the fitted k is in brackets.</div>
        ${hbars([
          { label: "Today", value: cpd.today_lt1km_per_day, color: C.s1 },
          { label: "Dec 2028, linear", value: cpd.y2028_linear_lt1km_per_day, color: C.s2, note: `(${num(cpd.y2028_linear_fitted_k_lt1km_per_day)})` },
          { label: "Dec 2028, exponential", value: cpd.y2028_exponential_lt1km_per_day, color: C.s3, note: `(${num(cpd.y2028_exponential_fitted_k_lt1km_per_day)})` },
        ], W, "Close approaches under 1 km per day, today and December 2028", (v) => num(v))}
        ${f.pairs ? `<div class="sub" style="margin-top:6px">Largest pair today: ${esc(f.pairs[0].pair.toLowerCase())}, ${num(f.pairs[0].today_lt1km_per_day)} a day.</div>` : ""}</div>`);
    }
    if (d.shells) {
      tiles.push(`<div class="tile"><h3>Encounters per altitude shell</h3>
        <div class="sub">This run, 25 km shells. Encounters under 1 km per day:</div>
        ${shellChart(d.shells, "lt1km_per_day", W, C.s1, "Encounters under 1 km per day by altitude shell", "encounters < 1 km per day")}
        <div class="sub" style="margin-top:6px">Objects screened per shell:</div>
        ${shellChart(d.shells, "objects", W, C.s2, "Objects per altitude shell", "objects")}</div>`);
    }
    if (d.pc) {
      const p = d.pc;
      tiles.push(`<div class="tile"><h3>Collision probability (Pc)</h3>
        <div class="sub">2D Pc per alert with an assumed position error of σ = ${p.sigma_km} km per object (public TLEs carry no covariance) and a combined hard-body radius of ${num(p.hbr_m_range[0], 1)}–${num(p.hbr_m_range[1], 1)} m from the radar cross-section class. Indicative, not operational.</div>
        <div class="stats3"><div><b class="big">${num(p.ge_1e4)}</b><small>alerts with Pc ≥ 10⁻⁴ (a common manoeuvre threshold)</small></div>
        <div><b class="big">${num(p.ge_1e5)}</b><small>Pc ≥ 10⁻⁵</small></div>
        <div><b class="big">${sci(p.max_pc)}</b><small>highest Pc</small></div></div>
        <div class="sub" style="margin-top:6px">${num(p.alerts)} alerts scored. Select an encounter to see its Pc.</div>
        ${p.cdm && p.cdm.length ? (() => {
          const best = p.cdm.find((r) => r.best_fit) || p.cdm[0];
          return `<div class="sub" style="margin-top:10px"><b style="color:${C.text}">Against the public CDMs.</b> ${num(best.matched_encounters)} encounters in this run match a public conjunction data message (${num(best.cdm_pc_positive)} with PC above 0). Ratio = our Pc / CDM PC.</div>
          <table class="mini"><tr><th class="r">σ (km)</th><th class="r">Compared</th><th class="r">Median ratio</th><th class="r">Spearman</th><th class="r">RMS log₁₀ error</th><th class="r">CDM above our max</th></tr>
          ${p.cdm.map((r) => `<tr><td class="r">${r.sigma_km}${r.best_fit ? " (best)" : ""}</td><td class="r">${num(r.compared)}</td><td class="r">${esc(r.ratio_median)}</td><td class="r">${num(r.spearman_rho, 2)}</td><td class="r">${num(r.rms_log10_error, 2)}</td><td class="r">${num(r.cdm_pc_above_our_pc_max)}</td></tr>`).join("")}</table>
          <div class="sub" style="margin-top:6px">${num(best.cdm_pc_above_our_pc_max)} of ${num(best.compared)} CDM PCs are above the highest Pc that any isotropic σ gives with our miss distance and hard-body radius${best.cdm_pc_above_our_pc_max > best.compared / 2 ? ", so no single assumed σ reproduces them" : ""}. ${Math.abs(best.spearman_rho) < 0.3 ? "The rankings do not agree either (Spearman near 0). " : ""}CDMs use special-perturbations orbits and real covariances.</div>`;
        })() : ""}</div>`);
    }
    const bd = d.boids;
    if (bd && bd.scenarios) {
      const names = Object.keys(bd.scenarios);
      // short labels: the bar chart's label column is 150 px
      const lab = (n) => ({ today: "Today", "2028_linear": "2028 linear", "2028_exponential": "2028 exp." }[n] || n.replace("_", " "));
      const row = (k, fmt) => names.map((n) => `<td class="r">${fmt(bd.scenarios[n][k])}</td>`).join("");
      tiles.push(`<div class="tile"><h3>Avoidance layer (boids), today vs 2028</h3>
        <div class="sub">${esc(bd.model || "behavioural what-if")}. Payloads steer with separation, alignment and cohesion on their shell; debris never steers. A what-if, not a manoeuvre plan.</div>
        ${hbars(names.flatMap((n, i) => [
          { label: `${lab(n)}, no steering`, value: bd.scenarios[n].close_passes_per_day_off, color: C.faint },
          { label: `${lab(n)}, steering`, value: bd.scenarios[n].close_passes_per_day_on, color: [C.s1, C.s2, C.s3][i % 3] },
        ]), W, "Close passes per day with and without steering", (v) => num(v, v < 10 ? 1 : 0))}
        <table class="mini"><tr><th></th>${names.map((n) => `<th class="r">${esc(lab(n))}</th>`).join("")}</tr>
        <tr><td>Agents</td>${row("agents", (v) => num(v))}</tr>
        <tr><td>Manoeuvres / day</td>${row("manoeuvres_per_day", (v) => num(v, 1))}</tr>
        <tr><td title="Sum of |steering acceleration| x time: kinematic effort of free sideways steering, not a burn plan">Steering effort / day (m/s)*</td>${row("total_dv_m_s_per_day", (v) => num(v))}</tr>
        <tr><td>Unavoidable passes / day</td>${row("unavoidable_passes_per_day", (v) => num(v, 1))}</tr></table>
        ${bd.calibration ? `<div class="sub" style="margin-top:6px"><b style="color:${C.text}">Calibration.</b> Without steering, the 2D shells give ${num(bd.calibration.ratio_boids_to_engine_same_shell, 1)}× the engine's 3D rate of sub-1 km encounters for the same objects (${num(bd.calibration.boids_baseline_close_passes_per_day)} vs ${num(bd.calibration.engine_alerts_lt1km_per_day_same_shell_agents)} a day): flattening a 25 km shell onto one sphere merges sub-shells that never meet in 3D. Read the ratios (steering on vs off, today vs 2028), not the absolute counts.</div>` : ""}
        <div class="sub" style="margin-top:6px">Close passes under 1 km per day. Unavoidable: at least one side cannot steer. *Kinematic steering effort on a 2D shell, far above what real thrusters deliver; it shows how much steering the rules ask for, not a Δv budget.</div></div>`);
    }
    if (d.validation) {
      const counts = {};
      d.validation.forEach((c) => (counts[c.status] = (counts[c.status] || 0) + 1));
      tiles.push(`<div class="tile"><h3>Data validation <span class="sub" style="font-weight:400">${Object.entries(counts).map(([s, n]) => `${n} ${s}`).join(" · ")}</span></h3>
        ${d.validation.map((c) => `<div class="chk">${chip(c.status)}<div><b>${esc(c.id)}</b> ${esc(c.title)}<div class="sub" style="margin:2px 0 0">${esc(checkDetail(c))}</div></div></div>`).join("")}</div>`);
    }
    if (!tiles.length) tiles.push(`<div class="tile"><h3>No dashboard data</h3><div class="sub">Build the page with <code>python console.py --from-db</code> to include the forecast, validation, Pc and avoidance results.</div></div>`);
    el.innerHTML = `<div class="dhead"><div><b>Dashboard</b> · run ${esc(m.run_id || "—")} · snapshot ${esc(m.snapshot_id || "—")}${m.screening_speed_km_s ? ` · screening ${num(m.screening_speed_km_s)} km/s` : ""}</div>
      <button class="btn" id="dashClose">Close</button></div><div class="grid">${tiles.join("")}</div>
      <div class="sub" style="margin-top:10px">Orbital data: U.S. Space Command, via Space-Track.org.</div>`;
  }

  root.Dashboard = { render };
})(typeof self !== "undefined" ? self : this);
