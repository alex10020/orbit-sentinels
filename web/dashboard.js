/* Sentinel Console dashboard: the analysis results next to the 3D view.
 *
 * Reads window.SENTINEL.dash (built by console.py; the database adds the last four):
 *   overview   this run at a glance: headline counts and distributions from the full alert table
 *   shells     objects and encounters per 25 km altitude shell for this run
 *   forecast   2028 forecast; .series drives the forecast explorer (four trend models per group,
 *              today's rates per group pair, backtest)
 *   boids      avoidance-layer results, today vs 2028
 *   pc         collision-probability summary for this run
 *   validation checks from pipeline/pg/03_validation.sql
 * Every panel checks that its data exists and leaves itself out if it does not.
 *
 * Layout: sections (forecast, this run, data checks) on a 12-track grid. Tiles of a section share
 * its rows evenly, so a row is always full and each chart is drawn at the width of its tile. A tile
 * that ends above the bottom of its row is drawn again with taller charts, so rows end level.
 * Charts are SVG. Every mark that carries a value has a data-tip: the same tooltip shows on hover
 * and when a focused chart is stepped through with the arrow keys.
 * Colours: categorical slots 1-4 of the validated dark palette; status colours always carry an
 * icon and a label.
 */
(function (root) {
  "use strict";

  const C = { s1: "#338ced", s2: "#e76624", s3: "#00a888", s4: "#d28e05", text: "#dbe6f5", muted: "#8295b0", faint: "#5a6c86",
    grid: "rgba(120,160,210,0.14)", panel: "#0a101c", good: "#0aac23", warning: "#fbb315", critical: "#dc3c3d", info: "#8295b0" };
  const STATUS = { PASS: ["✓", C.good], WARN: ["!", C.warning], FAIL: ["✕", C.critical], INFO: ["i", C.info] };
  // grid gap, #dash side padding, narrowest tile (two columns from 1280 to about 1650 px of window, as in the report), tile padding + border
  const GAP = 12, PADX = 18, MINW = 400, TILE_PAD = 30;
  const CH = 6.7;                                            // width of one character of chart text (11 px mono), for label room
  const esc = (s) => String(s).replace(/[&<>"'\n]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;", "\n": "&#10;" }[c]));
  // every number on the page: thousands separators, a true minus sign, never "-0"
  const num = (v, d = 0) => {
    if (v == null || !isFinite(v)) return "—";
    const r = Number(Number(v).toFixed(d)) || 0;
    return r.toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d }).replace("-", "−");
  };
  const signed = (x, d = 0) => (Number(Number(x).toFixed(d)) > 0 ? "+" : "") + num(x, d);
  // a ratio as a signed percentage: +14%, −5.0%, +0.4%
  const spct = (x) => `${signed(100 * x, Math.abs(100 * x) < 9.95 ? 1 : 0)}%`;
  const hrs = (n) => (n === 1 ? "hour" : `${n} hours`);
  // "1 encounter", "2 encounters"
  const count = (k, one, many = `${one}s`) => `${num(k)} ${k === 1 ? one : many}`;
  // a rate that can be small keeps a decimal or two, so 1 in 12 hours does not read "0 an hour"
  const rate = (v) => num(v, v > 0 && v < 10 && !Number.isInteger(v) ? (v < 1 ? 2 : 1) : 0);
  // one decimal only when the value has one (the analysis rounds to 0.1): 227,646 not 227,646.0
  const num1 = (v) => (v == null || !isFinite(v) ? "—" : num(v, Number.isInteger(+Number(v).toFixed(1)) ? 0 : 1));
  const pct = (part, whole, d = 0) => (whole > 0 ? `${num((100 * part) / whole, d)}%` : "—");
  const cap = (s) => String(s).replace(/^\w/, (c) => c.toUpperCase());
  // lower case for the middle of a sentence, keeping names: "Starlink", "LEO"
  const lc = (s) => String(s).toLowerCase().replace(/\bstarlink\b/g, "Starlink").replace(/\bleo\b/g, "LEO");
  const SUP = { "-": "⁻", 0: "⁰", 1: "¹", 2: "²", 3: "³", 4: "⁴", 5: "⁵", 6: "⁶", 7: "⁷", 8: "⁸", 9: "⁹" };
  const sci = (v, d = 1) => {
    if (v == null || !isFinite(v)) return "—";
    if (v === 0) return "0";
    const [m, e] = Number(v).toExponential(d).split("e");
    return `${m} × 10${String(+e).replace(/./g, (c) => SUP[c])}`;
  };
  const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  // "2028-12-31" -> "Dec 2028" / "31 Dec 2028"; anything else is returned as it came
  const fmtMonth = (s) => { const m = /^(\d{4})-(\d{2})/.exec(String(s)); return m && MON[+m[2] - 1] ? `${MON[+m[2] - 1]} ${m[1]}` : String(s); };
  const fmtDay = (s) => { const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(String(s)); return m && MON[+m[2] - 1] ? `${+m[3]} ${MON[+m[2] - 1]} ${m[1]}` : fmtMonth(s); };
  const fmtUtc = (ms) => { const t = new Date(ms), p = (n) => String(n).padStart(2, "0");
    return `${t.getUTCDate()} ${MON[t.getUTCMonth()]} ${t.getUTCFullYear()} ${p(t.getUTCHours())}:${p(t.getUTCMinutes())} UTC`; };

  // Legend marks: a square for bars, a line (with its dash pattern) for lines.
  const sq = (color) => `<svg width="10" height="10" aria-hidden="true"><rect width="10" height="10" rx="2" fill="${color}"/></svg>`;
  const ln = (color, dash) => `<svg width="18" height="6" aria-hidden="true"><line x1="0" x2="18" y1="3" y2="3" stroke="${color}" stroke-width="2"${dash ? ` stroke-dasharray="${dash}"` : ""}/></svg>`;
  const legend = (items) => `<div class="legend">${items.map(([mark, label]) => `<span>${mark}${esc(label)}</span>`).join("")}</div>`;
  // Tooltip text: lines joined by "\n"; the first is the heading. "[[#rrggbb]]" starts a line with a
  // square in that colour, "[[#rrggbb,7 3]]" with a line in that colour and dash pattern.
  const tipSq = (color, s) => `[[${color}]]${s}`;
  const tipLn = (color, dash, s) => `[[${color},${dash || ""}]]${s}`;
  const tipAttr = (lines) => ` data-tip="${esc(lines.join("\n"))}"`;

  // Value axis: 3 to 5 steps of 1, 2, 2.5 or 5 x 10^n, ending on the first step above the data.
  function axis(vmax) {
    if (!(vmax > 0)) return { max: 1, step: 0.5, n: 2 };
    const p0 = Math.pow(10, Math.floor(Math.log10(vmax)) - 1);
    let best = null;
    for (const p of [p0, p0 * 10, p0 * 100]) for (const f of [1, 2, 2.5, 5]) {
      const step = f * p, n = Math.ceil(vmax / step - 1e-9), max = n * step;
      if (n < 3 || n > 5) continue;
      if (!best || max < best.max * (1 - 1e-9) || (max <= best.max * (1 + 1e-9) && n < best.n)) best = { max, step, n };
    }
    return best || { max: vmax, step: vmax / 4, n: 4 };
  }
  // Tick label with the decimals its step needs: 12.5k not 13k, 1.25k not 1.3k, 0.25 not 0.3.
  function tick(v, step) {
    const a = Math.abs(v);
    if (a >= 1e6) return `${+(v / 1e6).toFixed(2)}M`;
    if (a >= 1000) return `${+(v / 1000).toFixed(2)}k`;
    const quarter = step.toExponential(1).startsWith("2.5") ? 1 : 0;
    const d = step >= 1 ? quarter : Math.min(4, Math.ceil(-Math.log10(step) - 1e-9) + quarter);
    return `${+v.toFixed(d)}`;
  }
  // Bar with a 4 px rounded data end, square at the baseline.
  function barPath(x, y, w, h, horizontal) {
    const r = Math.max(0, Math.min(4, (horizontal ? h : w) / 2, horizontal ? w : h));
    if (horizontal) return `M${x},${y}h${w - r}a${r},${r} 0 0 1 ${r},${r}v${h - 2 * r}a${r},${r} 0 0 1 ${-r},${r}h${-(w - r)}z`;
    return `M${x},${y + h}v${-(h - r)}a${r},${r} 0 0 1 ${r},${-r}h${w - 2 * r}a${r},${r} 0 0 1 ${r},${r}v${h - r}z`;
  }
  const f1 = (v) => (+v).toFixed(1);
  const txt = (x, y, s, o = {}) => `<text x="${x}" y="${y}" fill="${o.fill || C.muted}" font-size="${o.size || 11}" text-anchor="${o.anchor || "start"}"${o.weight ? ` font-weight="${o.weight}"` : ""} font-family="ui-monospace,Consolas,monospace">${esc(s)}</text>`;
  // A chart: the SVG is one image for a screen reader; the wrapper takes focus and the arrow keys.
  const chart = (w, h, body, label) => `<div class="chart" tabindex="0" role="group" aria-label="${esc(label)}. Use the left and right arrow keys to read the values.">` +
    `<svg width="${w}" height="${h}" viewBox="0 0 ${w} ${h}" role="img" aria-label="${esc(label)}">${body}</svg></div>`;
  const gridY = (L, R, W, y) => `<line x1="${L}" x2="${W - R}" y1="${f1(y)}" y2="${f1(y)}" stroke="${C.grid}"/>`;

  // ---------------------------------------------------------------- //
  // Column chart: one bar per bin. With o.inner the bar is a stack: o.inner at the bottom in
  // o.innerColor and the rest of vals[i] above it in o.color. Optional dashed reference line.
  // o: { color, inner, innerColor, line, xlabel(i), xevery, tip(i) -> lines, xtitle, ytitle, H }
  function columns(vals, W, label, o) {
    const H = o.H || 186, L = 46, R = 10, T = 24, B = 38;
    const n = vals.length, bw = (W - L - R) / n, base = H - B;
    const ax = axis(Math.max(...vals, ...(o.line || [])));
    const Y = (v) => T + (1 - v / ax.max) * (base - T);
    let b = txt(0, 11, o.ytitle || "");
    for (let k = 0; k <= ax.n; k++) { const v = k * ax.step; b += gridY(L, R, W, Y(v)) + txt(L - 6, Y(v) + 3.5, tick(v, ax.step), { anchor: "end" }); }
    const gap = bw > 6 ? 2 : bw > 3 ? 1 : 0.5;
    vals.forEach((v, i) => {
      const x = L + i * bw + gap / 2, w = Math.max(1, bw - gap), inner = o.inner ? Math.min(o.inner[i], v) : 0;
      if (v > inner) b += `<path d="${barPath(x, Y(v), w, base - Y(v), false)}" fill="${o.color}"/>`;
      if (inner > 0) {
        b += v > inner ? `<rect x="${x}" y="${f1(Y(inner))}" width="${w}" height="${f1(base - Y(inner))}" fill="${o.innerColor}"/>` +
          `<line x1="${x}" x2="${x + w}" y1="${f1(Y(inner))}" y2="${f1(Y(inner))}" stroke="${C.panel}"/>`      // 1 px between the two parts of a stack
          : `<path d="${barPath(x, Y(inner), w, base - Y(inner), false)}" fill="${o.innerColor}"/>`;
      }
    });
    if (o.line) b += `<polyline points="${o.line.map((v, i) => `${f1(L + (i + 0.5) * bw)},${f1(Y(v))}`).join(" ")}" fill="none" stroke="${C.text}" stroke-width="1.5" stroke-dasharray="4 3"/>`;
    vals.forEach((_, i) => { b += `<rect class="hit" x="${f1(L + i * bw)}" y="${T}" width="${f1(bw)}" height="${base - T}" fill="transparent"${tipAttr(o.tip(i))}/>`; });
    for (let i = 0; i <= n; i += o.xevery) b += txt(L + i * bw, base + 14, o.xlabel(i), { anchor: i === 0 ? "start" : i === n ? "end" : "middle" });
    if (o.xtitle) b += txt(L + (W - L - R) / 2, H - 5, o.xtitle, { anchor: "middle" });
    return chart(W, H, b, label);
  }

  // Horizontal bars with the value written after each bar. items: { label, value, color, note, tip, gap }
  function hbars(items, W, label, fmt, rowH = 24) {
    const pad = (rowH - 24) / 2;
    const L = Math.min(Math.round(W * 0.45), Math.max(...items.map((d) => d.label.length)) * CH + 14);
    const R = Math.max(...items.map((d) => (fmt(d.value) + (d.note ? `  ${d.note}` : "")).length)) * CH + 12;
    const vmax = Math.max(...items.map((d) => d.value)) || 1;
    let b = "", y = 3;
    items.forEach((d) => {
      y += d.gap || 0;
      const w = Math.max(2, (d.value / vmax) * (W - L - R));
      b += txt(L - 8, y + pad + 14, d.label, { anchor: "end", fill: C.text });
      b += `<path d="${barPath(L, y + pad + 4, w, 14, true)}" fill="${d.color || C.s1}"/>`;
      b += txt(L + w + 6, y + pad + 14, fmt(d.value), { fill: C.text }) + (d.note ? txt(L + w + 6 + (fmt(d.value).length + 2) * CH, y + pad + 14, d.note) : "");
      b += `<rect class="hit" x="0" y="${y}" width="${W}" height="${rowH}" fill="transparent"${tipAttr(d.tip || [`${d.label}: ${fmt(d.value)}`])}/>`;
      y += rowH;
    });
    return chart(W, y + 3, b, label);
  }

  // One bar per 25 km shell. Linear by default; the log scale shows the shells a linear axis flattens.
  function shellChart(s, key, W, o) {
    const H = (o.xtitle ? 194 : 180) + (o.extra || 0), L = 46, R = 10, T = 26, B = o.xtitle ? 38 : 24, base = H - B;
    const n = s.lo_km.length;
    // only the populated part of LEO, so the bars stay readable
    let a = s.objects.findIndex((v) => v > 0), z = n - 1 - [...s.objects].reverse().findIndex((v) => v > 0);
    if (a < 0) { a = 0; z = n - 1; }
    const vals = s[key].slice(a, z + 1), lo = s.lo_km.slice(a, z + 1), w = s.width_km;
    const vtop = Math.max(...vals), bw = (W - L - R) / vals.length;
    const pos = vals.filter((v) => v > 0);
    let Y, b = txt(0, 11, o.ytitle + (o.log ? " (log scale)" : ""));
    const fmt = (v) => num(v, v < 10 && !Number.isInteger(v) ? (v < 1 ? 2 : 1) : 0);
    if (o.log && pos.length) {
      const e0 = Math.floor(Math.log10(Math.min(...pos)) + 1e-9), e1 = Math.max(e0 + 1, Math.ceil(Math.log10(vtop) - 1e-9));
      Y = (v) => T + (1 - (Math.log10(v) - e0) / (e1 - e0)) * (base - T);
      for (let e = e0; e <= e1; e++) { const v = Math.pow(10, e); b += gridY(L, R, W, Y(v)) + txt(L - 6, Y(v) + 3.5, v >= 1000 ? `${v / 1000}k` : `${+v.toFixed(Math.max(0, -e))}`, { anchor: "end" }); }
    } else {
      const ax = axis(vtop);                                   // a chart with nothing in it keeps a 0 to 1 axis
      Y = (v) => T + (1 - v / ax.max) * (base - T);
      for (let k = 0; k <= ax.n; k++) { const v = k * ax.step; b += gridY(L, R, W, Y(v)) + txt(L - 6, Y(v) + 3.5, tick(v, ax.step), { anchor: "end" }); }
    }
    const gap = bw > 6 ? 2 : bw > 3 ? 1 : 0.5;
    const top = vals.map((v) => (v > 0 ? Math.min(Y(v), base - 1.5) : base));
    vals.forEach((v, i) => {
      if (v > 0) b += `<path d="${barPath(L + i * bw + gap / 2, top[i], Math.max(1, bw - gap), base - top[i], false)}" fill="${o.color}"/>`;
    });
    // on the linear axis the tallest bar carries its value: beside its top, on the side with more room,
    // past any neighbour tall enough to run into the text, and joined to the bar by a short line
    if (!o.log && vtop > 0) {
      const i = vals.indexOf(vtop), dir = i < vals.length / 2 ? 1 : -1, yb = top[i] + 4;
      let k = 0;
      while (vals[i + dir * (k + 1)] != null && top[i + dir * (k + 1)] < yb + 5) k++;
      const edge = L + (i + (dir > 0 ? 1 : 0)) * bw, x = edge + dir * (k * bw + 8);
      b += `<line x1="${f1(edge - dir * gap / 2)}" x2="${f1(x - dir * 3)}" y1="${f1(top[i] + 0.5)}" y2="${f1(top[i] + 0.5)}" stroke="${C.muted}"/>` +
        txt(f1(x), f1(yb), `${lo[i]}–${lo[i] + w} km: ${fmt(vtop)}`, { anchor: dir > 0 ? "start" : "end", fill: C.text });
    }
    vals.forEach((v, i) => { b += `<rect class="hit" x="${f1(L + i * bw)}" y="${T}" width="${f1(bw)}" height="${base - T}" fill="transparent"${tipAttr([`${lo[i]}–${lo[i] + w} km`, tipSq(o.color, `${fmt(v)} ${o.unit}`)])}/>`; });
    // altitude ticks on round numbers: every 200 km where the last two labels have room, otherwise every 400 km
    const hiKm = lo[lo.length - 1] + w;
    const every = bw * (200 / w) >= 48 ? 200 : 400, endTick = hiKm % every === 0;
    lo.forEach((km, i) => {
      if (km % every === 0 && !(endTick && i > 0 && W - R - (L + i * bw) < 48)) b += txt(L + i * bw, base + 14, `${km}`, { anchor: i === 0 ? "start" : "middle" });
    });
    if (endTick) b += txt(W - R, base + 14, `${hiKm}`, { anchor: "end" });
    if (o.xtitle) b += txt(L + (W - L - R) / 2, H - 5, o.xtitle, { anchor: "middle" });
    return chart(W, H, b, o.label + (o.log ? ", log scale" : ""));
  }

  // ---------------------------------------------------------------- //
  // This run: headline counts and four distributions from the full alert table.
  const kpi = (big, label, detail) => `<div class="kpi"><b class="big">${big}</b><span>${label}</span>${detail ? `<small>${detail}</small>` : ""}</div>`;

  function overviewTiles(ov, m, tiles) {
    const km = (v) => (v < 1 ? `${num(v * 1000)} m` : `${num(v, 2)} km`);
    const thr = num(ov.threshold_km, ov.threshold_km % 1 ? 1 : 0);
    if (!(ov.encounters > 0)) {                               // a run that found nothing says so
      tiles.push({ title: "This run at a glance", full: true, cls: " lead",
        body: () => `<p class="take">No encounters within ${thr} km in the ${num(ov.hours)} h window.</p>` });
      return;
    }
    tiles.push({ title: "This run at a glance", full: true, cls: " lead", body: (W) => {
      const ks = [
        [1, kpi(num(ov.encounters), `${ov.encounters === 1 ? "encounter" : "encounters"} within ${thr} km`, `${num(ov.per_day, ov.per_day < 10 ? 1 : 0)} a day`)],
        [1, kpi(num(ov.lt1km), "under 1 km", `${pct(ov.lt1km, ov.encounters, 1)} of all`)],
        [1, kpi(num(ov.lt100m), "under 100 m", `${pct(ov.lt100m, ov.encounters, 2)} of all`)],
        [1.35, kpi(km(ov.closest_km), "closest approach", ov.closest ? `<span class="nb">${esc(ov.closest.name_1)}</span> × <span class="nb">${esc(ov.closest.name_2)}</span>` : "")],
        ov.median_speed_km_s != null ? [1.05, kpi(`${num(ov.median_speed_km_s, 1)} km/s`, "median closing speed", `fastest ${num(ov.max_speed_km_s, 1)} km/s`)] : null,
        [1.05, kpi(num(ov.objects_involved), "objects with an encounter", m.screened_objects ? `of ${num(m.screened_objects)} screened (${pct(ov.objects_involved, m.screened_objects, ov.objects_involved < 0.01 * m.screened_objects ? 2 : 0)})` : "")],
      ].filter(Boolean);
      // one row where the tile is wide enough, otherwise full rows of three or two
      const cols = W >= 1000 ? ks.map(([fr]) => `minmax(0,${fr}fr)`).join(" ") : `repeat(${W >= 560 ? 3 : 2},minmax(0,1fr))`;
      return `<div class="sub">${ov.one_row_per_pair
        ? `Every pair the engine found within ${thr} km in the ${num(ov.hours)} h window, each counted once at its closest approach, not only the closest ones drawn on the globe.`
        : `Every encounter the engine found in the ${num(ov.hours)} h window, not only the closest ones drawn on the globe.`}</div>
      <div class="kpis" style="grid-template-columns:${cols}">${ks.map(([, k]) => k).join("")}</div>`;
    } });
    const mh = ov.miss_hist;
    if (mh) tiles.push({ title: "Miss distance", grow: true, body: (W, extra = 0) => {
      const n = mh.counts.length, w = mh.width_km, ss = mh.starlink_pairs, one = ss && mh.one_starlink_pairs;
      const sum = (a, i0 = 0, i1 = a.length) => a.slice(i0, i1).reduce((x, v) => x + v, 0);
      // the pairs tested against the line: all of them, or all but Starlink x Starlink when the build can tell
      const base = ss ? mh.counts.map((v, i) => v - ss[i]) : mh.counts;
      const nBase = sum(base), nSS = ss ? sum(ss) : 0;
      // random crossings fill the encounter plane evenly, so a ring of radius r holds counts in proportion to r
      const even = (a) => { const t = sum(a); return a.map((_, i) => (t * (2 * i + 1)) / (n * n)); };
      const expected = even(base);
      const sdev = base.map((v, i) => (expected[i] > 0 ? v / expected[i] - 1 : 0));
      const dev = Math.max(...sdev.map(Math.abs)), devPct = Math.ceil(100 * dev - 1e-9);       // rounded up: "within 15%" holds
      const rng = (i) => `${+(i * w).toFixed(2)}–${+((i + 1) * w).toFixed(2)} km`;
      const kmr = (i) => `${+(i * w).toFixed(2)}`;
      const who = ss ? "Pairs other than Starlink × Starlink" : "The encounters";
      // The whole histogram against the even spread: chi-square on n − 1 degrees of freedom, with its 5% and 0.1% points
      // from the Wilson–Hilferty formula (30.1 and 44 for 19). Under the first the bars agree with the line; over the
      // second they do not; between the two the page calls it the edge of counting noise. The test needs about 5
      // expected in the emptiest bar, the closest one.
      const testable = expected[0] >= 5, df = n - 1;
      const chi = sum(base.map((v, i) => (expected[i] > 0 ? (v - expected[i]) ** 2 / expected[i] : 0)));
      const point = (z) => df * Math.pow(1 - 2 / (9 * df) + z * Math.sqrt(2 / (9 * df)), 3);
      const limit = point(1.6449), beyond = point(3.0902);
      const chiText = `chi-square ${num(chi, chi < 100 ? 1 : 0)} on ${df} degrees of freedom; the 5% limit is ${num(limit, 1)}`;
      const upTo = `by up to ${num(devPct)}% in a bar`;
      // a lean: the closest bars all on one side of the line, by more than counting noise (3 standard deviations)
      const sign = Math.sign(sdev[0]);
      let k = 0;
      while (k < n && sign !== 0 && Math.sign(sdev[k]) === sign) k++;
      const near = sum(base, 0, k), nearE = sum(expected, 0, k), far = sum(base, k), farE = sum(expected, k);
      const lean = k >= 3 && k < n && nearE > 0 && Math.abs(near - nearE) / Math.sqrt(nearE) >= 3;
      // One side of the line: for every cut K, the encounters closer than K against the even spread, in standard
      // deviations of a binomial count. 3 at the worst of the n − 1 cuts is about a 5% test of the whole set of cuts.
      // It catches an excess or a shortfall confined to a few bars at either end, which the chi-square above can miss.
      let cut = 0, zCut = 0;
      for (let i = 1; i < n && nBase > 0; i++) {
        const f = (i * i) / (n * n), z = (sum(base, 0, i) - nBase * f) / Math.sqrt(nBase * f * (1 - f));
        if (Math.abs(z) > Math.abs(zCut)) { cut = i; zCut = z; }
      }
      const lopsided = Math.abs(zCut) >= 3;
      let verdict = "", split = "";
      if (nBase === 0) verdict = "";
      else if (!testable) verdict = `With ${ss ? `${count(nBase, "pair")} other than Starlink × Starlink` : count(nBase, "encounter")}, an even spread would put fewer than 5 in the closest bar: too few to test the bars against the dashed line.`;
      else if (chi <= limit && !lean && !lopsided) verdict = `${who} differ from the dashed line ${upTo}, no more than counting noise allows (${chiText}), and no range of close or wide passes holds clearly more or fewer than an even spread gives. On these tests the screen shows no sign of losing wide passes or inventing close ones.`;
      else if (lean) {
        verdict = `${who} ${dev > 0.2 ? `differ from the dashed line ${upTo} and` : `stay within ${num(devPct)}% of the dashed line in every bar, but`} ${sign > 0 ? "lean towards close passes" : "fall short on close passes"}: all ${k} bars under ${kmr(k)} km are ${sign > 0 ? "above" : "below"} the line (${spct(near / nearE - 1)} together, ${num(Math.abs(near - nearE))} encounters ${sign > 0 ? "more" : "fewer"} than an even spread gives) and the bars beyond are ${num(100 * Math.abs(far / farE - 1), 1)}% ${sign > 0 ? "below" : "above"} it together.`;
        if (one) {
          // the same test for the two kinds of other pair, each against its own even spread
          const none = base.map((v, i) => v - one[i]), e1 = sum(even(one), 0, k), e0 = sum(even(none), 0, k);
          const x1 = sum(one, 0, k) - e1, x0 = sum(none, 0, k) - e0;
          if (e1 > 0 && e0 > 0) split = ` Split by kind, pairs of one Starlink and another object are ${spct(x1 / e1)} under ${kmr(k)} km and pairs with no Starlink ${spct(x0 / e0)}${sign > 0 && x1 > 0 && x0 > 0 ? `, so the first kind accounts for ${pct(x1, x1 + x0)} of the excess` : ""}. This page does not test why.`;
        }
      } else if (lopsided) {
        const got = sum(base, 0, cut), want = sum(expected, 0, cut);
        verdict = `${who} differ from the dashed line ${upTo}, and not evenly on both sides of it: under ${kmr(cut)} km there are ${num(got)} where an even spread gives ${num(want)} (${spct(got / want - 1)}), ${num(Math.abs(zCut), 1)} standard deviations of counting noise ${zCut > 0 ? "above" : "below"} it.`;
      } else if (chi <= beyond) verdict = `${who} differ from the dashed line ${upTo}, at the edge of what counting noise allows (${chiText}). That is too little to call a departure from the even spread.`;
      else {
        // beyond noise, but not a lean: name the bar that stands out most against its own counting noise
        const z = base.map((v, i) => (v - expected[i]) / Math.sqrt(expected[i])), j = z.reduce((b, v, i) => (Math.abs(v) > Math.abs(z[b]) ? i : b), 0);
        verdict = `${who} differ from the dashed line ${upTo}, more than counting noise allows (${chiText}). The clearest difference is in the ${rng(j)} bar: ${num(base[j])} against ${num(expected[j])} if spread evenly (${spct(sdev[j])}).`;
      }
      // Starlink × Starlink is kept out of the line; whether it piles up under the first bar is measured, not assumed
      // (a pile-up: their share of the first bar is above their overall share by 3 standard deviations of a binomial count)
      const shareAll = ov.encounters > 0 ? nSS / ov.encounters : 0, share0 = ss && mh.counts[0] > 0 ? ss[0] / mh.counts[0] : 0;
      const piles = !!ss && share0 > 1.2 * shareAll && ss[0] - mh.counts[0] * shareAll >= 3 * Math.sqrt(mh.counts[0] * shareAll * (1 - shareAll));
      const ssNote = ss && nSS > 0 && mh.counts[0] > 0 ? ` Starlink × Starlink pairs are ${pct(nSS, ov.encounters)} of all encounters ${piles ? "but" : "and"} ${pct(ss[0], mh.counts[0])} of those under ${num(w, 2)} km. One operator arranges and steers both satellites, so ${piles ? "those crossings are not random" : "they are kept out of the comparison with the line"}.` : "";
      return `<div class="sub">Encounters per ${num(w, 2)} km of miss distance at closest approach.</div>
        ${legend(ss ? [[sq(C.s1), "other pairs"], [sq(C.s4), "Starlink × Starlink"], [ln(C.text, "4 3"), "other pairs if spread evenly"]]
          : [[sq(C.s1), "encounters"], [ln(C.text, "4 3"), "if spread evenly"]])}
        ${columns(mh.counts, W, "Encounters by miss distance", { color: ss ? C.s4 : C.s1, inner: ss ? base : null, innerColor: C.s1, line: expected,
          xevery: Math.max(1, Math.round(1 / w)), xlabel: (i) => `${+(i * w).toFixed(2)}`, xtitle: "miss distance, km", ytitle: "encounters", H: 186 + extra,
          tip: (i) => (ss ? [rng(i), tipSq(C.s1, `other pairs: ${num(base[i])}`), tipLn(C.text, "4 3", `other pairs if spread evenly: ${num(expected[i])} (${spct(sdev[i])})`), tipSq(C.s4, `Starlink × Starlink: ${num(ss[i])}`)]
            : [rng(i), tipSq(C.s1, `encounters: ${num(mh.counts[i])}`), tipLn(C.text, "4 3", `if spread evenly: ${num(expected[i])} (${spct(sdev[i])})`)]) })}
        ${verdict ? `<p class="take">${verdict}</p>` : ""}
        <p class="note">Objects that cross at random are spread evenly over the encounter plane, so the count in each ring grows in step with its radius.${split}${ssNote}</p>`;
    } });
    const sh = ov.speed_hist;
    if (sh) tiles.push({ title: "Closing speed", grow: true, body: (W, extra = 0) => {
      const peak = sh.counts.indexOf(Math.max(...sh.counts)), all = sh.counts.reduce((a, v) => a + v, 0);
      const fast = sh.counts.slice(10).reduce((a, v) => a + v, 0);
      return `<div class="sub">Encounters per 1 km/s of relative speed at closest approach.</div>
        ${columns(sh.counts, W, "Encounters by closing speed", { color: C.s3, xevery: sh.counts.length > 12 ? 2 : 1, xlabel: (i) => `${i}`, H: 186 + extra,
          xtitle: "closing speed, km/s", ytitle: "encounters",
          tip: (i) => [`${i}–${i + 1} km/s`, tipSq(C.s3, `encounters: ${num(sh.counts[i])} (${pct(sh.counts[i], all, 1)})`)] })}
        <p class="take">${all < 30 ? `${count(all, "encounter")}: too few to read a distribution from.`
          : `The most common closing speed is ${peak}–${peak + 1} km/s, with ${pct(sh.counts[peak], all)} of the encounters.${sh.counts.length > 10 ? ` ${pct(fast, all)} close faster than 10 km/s.` : ""}`}</p>
        <p class="note">Two objects in LEO each move at about 7.5 km/s, so orbits that cross at a wide angle close at 10–15 km/s. Slow encounters are objects in nearly the same orbit.${m.screening_speed_km_s ? ` The screen is sized for up to ${num(m.screening_speed_km_s)} km/s.` : ""}</p>`;
    } });
    if (ov.type_pairs && ov.type_pairs.length) tiles.push({ title: "Who meets whom", low: true, body: (W) => {
      const tp = ov.type_pairs, top = tp.slice(0, 7), rest = tp.slice(7);
      const vmax = Math.max(...tp.map((p) => p.encounters));
      // in a narrow tile the bar goes on its own line under the row, so it keeps its length
      const stack = W < 640;
      const bar = (p, color) => `<div class="bar"><i style="width:${Math.max(0.5, (100 * p.encounters) / vmax).toFixed(1)}%;background:${color}"></i></div>`;
      const row = (name, p, color) => `<tr><td>${esc(name)}</td>${stack ? "" : `<td class="barcol">${bar(p, color)}</td>`}
        <td class="r">${num(p.encounters)}</td><td class="r">${pct(p.encounters, ov.encounters, 1)}</td><td class="r">${num(p.lt1km)}</td></tr>${stack ? `<tr class="barrow" aria-hidden="true"><td colspan="4">${bar(p, color)}</td></tr>` : ""}`;
      const sum = (a, k) => a.reduce((s, p) => s + p[k], 0);
      const debris = sum(tp.filter((p) => p.debris), "encounters"), first = tp[0];
      return `<div class="sub">Encounters by the types of the two objects.</div>
        ${legend([[sq(C.s1), "no debris"], [sq(C.s2), "involves debris"]])}
        <table class="mini bars${stack ? " stack" : ""}"><thead><tr><th scope="col">Pair</th>${stack ? "" : '<th scope="col" class="barcol"><span class="vh">Bar</span></th>'}<th scope="col" class="r">Encounters</th><th scope="col" class="r">Share</th><th scope="col" class="r">&lt; 1 km</th></tr></thead><tbody>
        ${top.map((p) => row(p.pair, p, p.debris ? C.s2 : C.s1)).join("")}
        ${rest.length ? row(`${rest.length} other combination${rest.length > 1 ? "s" : ""}`, { encounters: sum(rest, "encounters"), lt1km: sum(rest, "lt1km") }, C.faint) : ""}</tbody></table>
        <p class="take">${pct(debris, ov.encounters)} of encounters involve debris, which cannot move out of the way.</p>
        <p class="note">${esc(first.pair)} pairs are ${pct(first.encounters, ov.encounters)} of all encounters${ov.lt1km > 0 ? ` and ${pct(first.lt1km, ov.lt1km)} of those under 1 km` : ""}.</p>`;
    } });
    const hr = ov.hourly;
    if (hr) tiles.push({ title: "Encounters per hour", grow: true, body: (W, extra = 0) => {
      const hs = hr.starlink_pairs, n = hr.all.length, xevery = n > 36 ? 12 : n > 12 ? 6 : n > 6 ? 2 : 1;
      const avg = (a, i0, i1) => a.slice(i0, i1).reduce((s, v) => s + v, 0) / Math.max(1, i1 - i0);
      // variance of a mean rate over hours i0 to i1: counting noise or the scatter between those hours, whichever is larger
      const vmean = (a, i0, i1) => {
        const k = Math.max(1, i1 - i0), mu = avg(a, i0, i1);
        const s2 = k > 1 ? a.slice(i0, i1).reduce((s, v) => s + (v - mu) ** 2, 0) / (k - 1) : 0;
        return Math.max(mu, s2) / k;
      };
      // two spans differ only when their means are more than 3 standard deviations of that noise apart
      const clear = (a, i0, i1, j0, j1) => Math.abs(avg(a, j0, j1) - avg(a, i0, i1)) >= 3 * Math.sqrt(vmean(a, i0, i1) + vmean(a, j0, j1));
      const q = Math.max(1, Math.floor(n / 6));                 // first sixth of the window against a late sixth
      const canTrend = n >= 2 * q;                              // a 1 h window has no start and end to compare
      // the end of the window: the last 2 hours against the 10 before them
      const TAIL = 2, REF = 10, hasTail = n >= TAIL + REF + q;
      const endOf = (a) => (hasTail ? { last: avg(a, n - TAIL, n), ref: avg(a, n - TAIL - REF, n - TAIL) } : null);
      const jumps = (a) => { const e = endOf(a); return !!e && e.ref > 0 && e.last > 1.2 * e.ref && clear(a, n - TAIL - REF, n - TAIL, n - TAIL, n); };
      const lead = hs || hr.all, eLead = endOf(lead), endJump = jumps(lead);
      // with a jump at the end, the late sixth is taken just before it
      const l0 = endJump ? n - TAIL - q : n - q, l1 = l0 + q;
      const early = `in the first ${hrs(q)}`, late = endJump ? `in hours ${l0}–${l1}` : `in the last ${hrs(q)}`;
      // 0: level (within 10%); 1 or −1: a rise or fall beyond the noise; null: a difference the noise could explain
      const trend = (a) => {
        const a0 = avg(a, 0, q), a1 = avg(a, l0, l1);
        if ((a0 === 0 && a1 === 0) || (a0 > 0 && Math.abs(a1 / a0 - 1) <= 0.1)) return 0;
        return clear(a, 0, q, l0, l1) ? (a1 > a0 ? 1 : -1) : null;
      };
      const NOISE = "the difference is within the noise of the hourly counts";
      const others = (a, name = "Other") => {
        const a0 = avg(a, 0, q), a1 = avg(a, l0, l1), tr = trend(a);
        return tr === 0 ? `${name} pairs stay level: ${rate(a0)} an hour ${early}, ${rate(a1)} ${late}.`
          : tr == null ? `${name} pairs: ${rate(a0)} an hour ${early}, ${rate(a1)} ${late}; ${NOISE}.`
            : `${name} pairs ${tr > 0 ? "rise" : "fall"} from ${rate(a0)} an hour ${early} to ${rate(a1)} ${late}.`;
      };
      const starlink = (a, too, more) => {
        const a0 = avg(a, 0, q), a1 = avg(a, l0, l1), tr = trend(a);
        return tr === 0 ? `Starlink × Starlink stays level${too ? " too" : ""}, at ${rate(a0)} and ${rate(a1)} an hour.`
          : tr == null ? `Starlink × Starlink: ${rate(a0)} and ${rate(a1)} an hour; ${NOISE}.`
            : `Starlink × Starlink ${a1 > 1.2 * a0 ? "climbs" : a1 > a0 ? "rises" : "falls"} from ${rate(a0)} to ${rate(a1)} an hour${more || ""}.`;
      };
      const x2 = Math.round(0.4 * extra);                       // spare height of the row, shared by the two charts
      const o = { xevery, xlabel: (i) => `${i}`, xtitle: "hours from the start of the window", ytitle: "encounters per hour", H: 186 + extra - x2 };
      const sub = `<div class="sub">${ov.one_row_per_pair
        ? "Pairs by the hour of their closest approach. The alert table keeps one row per pair, its tightest pass in the window, so a pair that passes more than once is counted once."
        : "Each hour of the forecast window, by time of closest approach."}</div>`;
      // what the jump at the end is, and a cause only where the table has one row per pair
      const endTake = (name, e, eOther) => `<p class="take">In the last ${hrs(TAIL)} ${name} jumps to ${rate(e.last)} an hour, from ${rate(e.ref)} in the ${REF} hours before${eOther ? `; other pairs go from ${rate(eOther.ref)} to ${rate(eOther.last)}` : ""}.</p>`;
      const causes = [];
      if (endJump && ov.one_row_per_pair) causes.push(`A likely cause of the jump in the last ${hrs(TAIL)}: with one row per pair, a pair that is still closing when the window ends is counted at its last pass before the end, so the final orbit collects pairs whose tightest pass would come later.`);
      // neither cause is tested here, and the page says so
      const causeNotes = () => causes.map((c, i) => `<p class="note">${c}${i < causes.length - 1 ? "" : causes.length > 1 ? " This page does not test either cause." : " This page does not test it."}</p>`).join("");
      if (hs) {
        const rest = hr.all.map((v, i) => v - hs[i]);
        const level = trend(rest) === 0, rising = trend(hs) === 1 && avg(hs, l0, l1) > 1.2 * avg(hs, 0, q);
        if (canTrend && level && rising) causes.push("A likely cause of the climb: an element set does not contain the station-keeping burns Starlink will make, so the predicted satellites drift out of their slots as the forecast runs. Read late Starlink × Starlink encounters with that in mind.");
        return `${sub}
          ${legend([[sq(C.s1), "other pairs"], [sq(C.s4), "Starlink × Starlink"]])}
          ${columns(hr.all, W, "Encounters per hour of the forecast window", { ...o, color: C.s4, inner: rest, innerColor: C.s1,
            tip: (i) => [`Hour ${i}–${i + 1}`, tipSq(C.s1, `other pairs: ${num(rest[i])}`), tipSq(C.s4, `Starlink × Starlink: ${num(hs[i])}`), `all: ${num(hr.all[i])}, of which ${num(hr.lt1km[i])} under 1 km`] })}
          ${canTrend ? `<p class="take">${others(rest)} ${starlink(hs, level)}</p>` : ""}${endJump ? endTake("Starlink × Starlink", eLead, endOf(rest)) : ""}
          ${(() => {
            const s1k = hr.lt1km_starlink_pairs, o1 = { ...o, H: 140 + x2, ytitle: "encounters under 1 km per hour" }, lab = "Encounters under 1 km per hour of the forecast window";
            const none = '<p class="take">No encounter under 1 km in this window.</p>';
            if (!s1k) return `<div class="dct"><b>Of which under 1 km</b> · all pairs</div>
              ${columns(hr.lt1km, W, lab, { ...o1, color: C.s3, tip: (i) => [`Hour ${i}–${i + 1}`, tipSq(C.s3, `under 1 km: ${num(hr.lt1km[i])}${hr.all[i] > 0 ? ` (${pct(hr.lt1km[i], hr.all[i], 1)} of the hour's encounters)` : ""}`)] })}
              ${!hr.lt1km.some((v) => v > 0) ? none : canTrend ? `<p class="take">Under 1 km: ${rate(avg(hr.lt1km, 0, q))} an hour ${early}, ${rate(avg(hr.lt1km, l0, l1))} ${late}.</p>` : ""}`;
            const r1k = hr.lt1km.map((v, i) => v - s1k[i]), all1 = hr.lt1km.reduce((x, v) => x + v, 0);
            const a0 = avg(r1k, 0, q), a1 = avg(r1k, l0, l1), b0 = avg(s1k, 0, q), b1 = avg(s1k, l0, l1), moved = trend(s1k) === 1 || trend(s1k) === -1;
            return `<div class="dct"><b>Of which under 1 km</b> · same colours</div>
              ${columns(hr.lt1km, W, lab, { ...o1, color: C.s4, inner: r1k, innerColor: C.s1,
                tip: (i) => [`Hour ${i}–${i + 1} · under 1 km`, tipSq(C.s1, `other pairs: ${num(r1k[i])}`), tipSq(C.s4, `Starlink × Starlink: ${num(s1k[i])}`)] })}
              ${all1 > 0 ? `<p class="take">${canTrend ? `${others(r1k, "Under 1 km, other")} ${starlink(s1k, trend(r1k) === 0, moved && b1 > a1 && b0 < a0 ? ", from fewer than the other pairs to more" : "")} ` : ""}Over the whole window Starlink × Starlink pairs are ${pct(s1k.reduce((x, v) => x + v, 0), all1)} of the encounters under 1 km.</p>` : none}`;
          })()}
          ${causeNotes()}`;
      }
      return `${sub}
        ${legend([[sq(C.s1), "all encounters"], [sq(C.s4), "of which under 1 km"]])}
        ${columns(hr.all, W, "Encounters per hour of the forecast window", { ...o, H: 186 + extra, color: C.s1, inner: hr.lt1km, innerColor: C.s4,
          tip: (i) => [`Hour ${i}–${i + 1}`, tipSq(C.s1, `encounters: ${num(hr.all[i])}`), tipSq(C.s4, `of which under 1 km: ${num(hr.lt1km[i])}`)] })}
        ${canTrend ? `<p class="take">${rate(avg(hr.all, 0, q))} encounters an hour ${early}, ${rate(avg(hr.all, l0, l1))} ${late}.</p>` : ""}${endJump ? endTake("the count", eLead, null) : ""}${causeNotes()}`;
    } });
  }

  const ui = { shellLog: false };
  function shellTile(s, m) {
    // the object bars count the objects this page carries. That is the screened population only while no
    // population flag (--include-deep-space, --max-epoch-age) has changed it, so the label says which it is.
    const screened = m.screened_objects != null && m.objects === m.screened_objects;
    return { title: "Encounters per altitude shell", grow: true, body: (W, extra = 0) => {
      const w = s.width_km, enc = s.lt1km_per_day, tot = enc.reduce((a, v) => a + v, 0), objs = s.objects.reduce((a, v) => a + v, 0);
      // the busiest shells: up to three, until they hold three quarters of the encounters
      const order = enc.map((v, i) => i).sort((i, j) => enc[j] - enc[i]);
      let pick = [], share = 0;
      for (const i of order.slice(0, 3)) { if (share >= 0.75 * tot || enc[i] <= 0) break; pick.push(i); share += enc[i]; }
      pick.sort((i, j) => i - j);
      const cnt = s.lt1km ? s.lt1km.reduce((a, v) => a + v, 0) : null;      // the count behind the rates, when the build gives it
      let take = "";
      if (cnt != null && cnt > 0 && cnt < 20) take = `<p class="take">${count(cnt, "encounter")} under 1 km in the shells: too few to say where they concentrate.</p>`;
      else if (tot > 0 && pick.length) {
        const run = pick.every((i, k) => k === 0 || i === pick[k - 1] + 1);
        const where = pick.length === 1 ? `The ${s.lo_km[pick[0]]}–${s.lo_km[pick[0]] + w} km shell holds`
          : run ? `The ${pick.length} shells from ${s.lo_km[pick[0]]} to ${s.lo_km[pick[pick.length - 1]] + w} km hold`
            : `The shells starting at ${pick.map((i) => s.lo_km[i]).join(", ")} km hold`;
        const eShare = share / tot, oShare = pick.reduce((a, i) => a + s.objects[i], 0) / Math.max(1, objs);
        take = `<p class="take">${where} ${num(100 * eShare)}% of the encounters under 1 km and ${num(100 * oShare)}% of the objects${screened ? "" : " on this page"}.${eShare >= 1.5 * oShare ? " Encounters are far more concentrated than the objects are." : ""}</p>`;
      }
      const seg = (log, name) => `<button type="button" class="btn${ui.shellLog === log ? " on" : ""}" data-shell-scale="${log ? "log" : "linear"}" aria-pressed="${ui.shellLog === log}">${name}</button>`;
      return `<div class="sub">This run, one bar per ${w} km shell.</div>
        <div class="tools"><span class="lab" id="shellScaleLab">Scale</span><div class="seg" role="group" aria-labelledby="shellScaleLab">${seg(false, "Linear")}${seg(true, "Log")}</div></div>
        ${shellChart(s, "lt1km_per_day", W, { color: C.s1, label: `Encounters under 1 km per day by ${w} km altitude shell`, unit: "encounters under 1 km a day", ytitle: "encounters under 1 km per day", log: ui.shellLog, extra: Math.ceil(extra / 2) })}
        ${shellChart(s, "objects", W, { color: C.s2, label: `Objects ${screened ? "screened" : "on this page"} per ${w} km altitude shell`, unit: "objects", ytitle: screened ? "objects screened" : "objects on this page", xtitle: "altitude, km", log: ui.shellLog, extra: Math.floor(extra / 2) })}
        ${take}
        <p class="note">${ui.shellLog ? "On the log scale each grid line is ten times the one below; shells with no encounters have no bar." : "The log scale shows the shells that the linear axis flattens."}</p>`;
    } };
  }

  function chip(status, text) {
    const [icon, color] = STATUS[status] || STATUS.INFO;
    return `<span class="chip" style="color:${color};border-color:${color}66"><span aria-hidden="true">${icon}</span> ${esc(text || status)}</span>`;
  }

  // A column of pipeline/pg/03_validation.sql as words. A unit is read only from the end of the column's own name
  // ("screening_speed_km_s" is "screening speed" in km/s) and goes after a numeric value. Names that would not read
  // as words have them here, as the file defines them: max(relative_speed_km_s), count(*) FILTER (WHERE sigma_km = 1),
  // count(*), count(DISTINCT sigma_km). Only the label changes; the value is the row's own.
  const COL_WORDS = { max_rel_km_s: "highest relative speed", pc_rows_sigma_1: "Pc rows at σ = 1 km", pc_rows_all_sigmas: "Pc rows, all σ", sigmas: "σ values" };
  const COL_CASE = { pc: "Pc", cdm: "CDM", cdms: "CDMs", sql: "SQL", gp: "GP", tca: "TCA" };
  const COL_UNIT = { km_s: "km/s", km: "km", m: "m", s: "s" };
  function colText(k, v) {
    const m = /_(km_s|km|m|s)$/.exec(k);
    const unit = m && v != null && v !== "" && isFinite(Number(v)) ? ` ${COL_UNIT[m[1]]}` : "";
    const words = COL_WORDS[k] || (unit ? k.slice(0, m.index) : k).split("_").map((w) => COL_CASE[w] || w).join(" ");
    return `${words}: ${typeof v === "number" ? num(v, Number.isInteger(v) ? 0 : 2) : v ?? "—"}${unit}`;
  }
  function checkDetail(c) {
    const r = c.rows[0];
    if (!r) return "no rows";                                // returns HTML: every value is escaped below
    const skip = new Set(["source", "file_name", "engine_run_id", "snapshot_id", "earlier", "later"]);
    const parts = Object.entries(r).filter(([k]) => !skip.has(k)).slice(0, 4)
      .map(([k, v]) => colText(k, v))
      .map((s) => (s.length <= 48 ? `<span class="nb">${esc(s)}</span>` : esc(s)));        // long free text may still wrap
    return (c.n_rows > 1 ? `<span class="nb">first of ${num(c.n_rows)} rows</span> · ` : "") + parts.join(" · ");
  }

  // ---------------------------------------------------------------- //
  // Forecast explorer: population, detections and collision risk to Dec 2028 under four trend models.
  // Inputs (forecast_series.json): per-model population paths per group, and today's rates per group
  // pair. A pair's rate at time t is today's rate x (N_a(t)/N_a(0) x N_b(t)/N_b(0))^(k/2).
  // Model colours: categorical slots 1-4 (adjacent pairs validated on this surface), plus a dash
  // pattern per model and direct end labels, so colour is never the only cue.
  const MODEL_C = { linear: C.s1, exponential: C.s2, quadratic: C.s3, damped: C.s4 };
  const MODEL_DASH = { linear: "7 3", exponential: "2 3", quadratic: "9 3 2 3", damped: "1 3" };
  const MODEL_NAME = { linear: "Linear", exponential: "Exponential", quadratic: "Quadratic", damped: "Damped" };
  const METRICS = {
    objects: { button: "Objects", title: "Objects in LEO", unit: "objects", axis: "objects" },
    lt5: { button: "Detections < 5 km", title: "Close approaches the engine flags (< 5 km) per day", unit: "a day", axis: "close approaches under 5 km per day" },
    lt1: { button: "< 1 km", title: "Close approaches under 1 km per day", unit: "a day", axis: "close approaches under 1 km per day" },
    risk: { button: "Collision risk", title: "Collision risk: summed Pc, today = 100", unit: "index", axis: "summed Pc, index (today = 100)" },
  };
  const gname = (g) => (g === "ALL" ? "All LEO" : cap(g.toLowerCase()));
  const yearOf = (s) => Date.parse(s + "T00:00:00Z") / (365.25 * 86400000) + 1970;
  const fx = { metric: "objects", group: "ALL", k: "2", noSS: false,
    models: { linear: true, exponential: true, quadratic: true, damped: true } };
  let FX = null;                                     // { el, S, W } of the current render
  // rates per day keep a decimal when they are small, so a small group does not read "0 a day"
  const fxFmt = (v) => num(v, (fx.metric === "lt5" || fx.metric === "lt1") && Math.abs(v) < 100 ? (Math.abs(v) < 10 ? 2 : 1) : 0);

  function fxSeries(S) {
    const n = S.dates.length, out = { raw0: 0 };
    const popOf = (m, g) => (g === "ALL" ? S.dates.map((_, i) => S.groups.reduce((a, gg) => a + S.population[m][gg][i], 0)) : S.population[m][g]);
    if (fx.metric === "objects") {
      S.models.forEach((m) => (out[m] = popOf(m, fx.group)));
      out.raw0 = out[S.models[0]][0];
      return out;
    }
    const key = fx.metric === "risk" ? "pc" : fx.metric;
    const k = fx.k === "2" ? 2 : S.k_fitted;
    const pairs = S.pairs.filter((p) => (fx.group === "ALL" || p.ga === fx.group || p.gb === fx.group) &&
      !(fx.noSS && p.ga === "STARLINK" && p.gb === "STARLINK"));
    S.models.forEach((m) => {
      const fac = {};
      // growth factor per group; groups without a path (analyst objects) are held flat
      const f = (g) => fac[g] || (fac[g] = S.population[m][g] ? S.population[m][g].map((v) => (S.population[m][g][0] > 0 ? v / S.population[m][g][0] : 1)) : null);
      const vals = new Array(n).fill(0);
      pairs.forEach((p) => {
        const a = f(p.ga), b = f(p.gb);
        for (let i = 0; i < n; i++) vals[i] += (p[key] || 0) * Math.pow((a ? a[i] : 1) * (b ? b[i] : 1), k / 2);
      });
      out.raw0 = vals[0];
      out[m] = fx.metric === "risk" ? vals.map((v) => (vals[0] > 0 ? (100 * v) / vals[0] : 0)) : vals;
    });
    return out;
  }

  function fxHistory(S) {
    if (fx.metric !== "objects") return null;
    const idx = S.history.dates.map((_, i) => i).filter((i) => S.history.dates[i] >= "2018");
    return { d: idx.map((i) => S.history.dates[i]), t: idx.map((i) => yearOf(S.history.dates[i])),
      v: idx.map((i) => (fx.group === "ALL" ? S.groups.reduce((a, g) => a + S.history[g][i], 0) : S.history[fx.group][i])) };
  }

  function fxChart(S, ser, hist, W) {
    const H = hist ? 306 : 292, L = 52, R = 130, T = 26, B = hist ? 40 : 26, base = H - B;
    const tf = S.dates.map(yearOf), show = S.models.filter((m) => fx.models[m]), M = METRICS[fx.metric];
    const t0 = hist ? hist.t[0] : tf[0] - 0.06, t1 = tf[tf.length - 1];
    const ax = axis(Math.max(...(hist ? hist.v : [0]), ...show.flatMap((m) => ser[m]), ser[S.models[0]][0]));
    const X = (t) => L + ((t - t0) / (t1 - t0)) * (W - L - R), Y = (v) => T + (1 - v / ax.max) * (base - T);
    let b = txt(0, 11, M.axis);
    for (let k = 0; k <= ax.n; k++) { const v = k * ax.step; b += gridY(L, R, W, Y(v)) + txt(L - 6, Y(v) + 3.5, tick(v, ax.step), { anchor: "end" }); }
    const step = t1 - t0 > 4 ? 2 : 1;
    for (let yr = Math.ceil(t0 / step) * step; yr <= t1 + 1e-6; yr += step) b += txt(X(yr), base + 15, String(yr), { anchor: "middle" });
    b += `<line x1="${f1(X(tf[0]))}" x2="${f1(X(tf[0]))}" y1="${T}" y2="${base}" stroke="${C.faint}" stroke-dasharray="2 3"/>`;
    // which side of today is which: under the years, where no line or label of the plot can reach
    if (hist) b += `<line x1="${f1(X(tf[0]))}" x2="${f1(X(tf[0]))}" y1="${base + 21}" y2="${H - 2}" stroke="${C.faint}"/>` +
      txt(X(tf[0]) - 7, H - 5, "catalogued", { anchor: "end" }) + txt(X(tf[0]) + 7, H - 5, "forecast");
    if (hist) b += `<polyline points="${hist.t.map((t, i) => `${f1(X(t))},${f1(Y(hist.v[i]))}`).join(" ")}" fill="none" stroke="${C.text}" stroke-width="2"/>`;
    show.forEach((m) => {
      b += `<polyline points="${tf.map((t, i) => `${f1(X(t))},${f1(Y(ser[m][i]))}`).join(" ")}" fill="none" stroke="${MODEL_C[m]}" stroke-width="2" stroke-dasharray="${MODEL_DASH[m]}"/>`;
    });
    // direct end labels, nudged apart
    const ends = show.map((m) => ({ m, v: ser[m][ser[m].length - 1] })).sort((a, b2) => b2.v - a.v);
    let prev = -1e9;
    ends.forEach((e) => {
      const y = Math.max(Y(e.v), prev + 13);
      prev = y;
      b += `<line x1="${W - R + 2}" x2="${W - R + 12}" y1="${f1(y)}" y2="${f1(y)}" stroke="${MODEL_C[e.m]}" stroke-width="2" stroke-dasharray="${MODEL_DASH[e.m]}"/>` +
        txt(W - R + 16, y + 4, `${fxFmt(e.v)} ${e.m === "exponential" ? "exp." : e.m}`, { fill: C.text });
    });
    const v0 = ser[S.models[0]][0];
    // "today" label left of the point when history fills that side, otherwise above it to the right
    b += `<circle cx="${f1(X(tf[0]))}" cy="${f1(Y(v0))}" r="3.5" fill="${C.text}"/>` +
      (hist ? txt(X(tf[0]) - 7, Y(v0) - 9, `${fxFmt(v0)} today`, { anchor: "end", fill: C.text })
        : txt(X(tf[0]) + 7, Y(v0) - 10, `${fxFmt(v0)} today`, { fill: C.text }));
    // one hover column per month: catalogued months left of today, forecast months right of it
    const col = (xa, xb, lines) => `<rect class="hit" x="${f1(xa)}" y="${T}" width="${f1(Math.max(0.5, xb - xa))}" height="${base - T}" fill="transparent"${tipAttr(lines)}/>`;
    if (hist) {
      const hi = hist.t.map((_, i) => i).filter((i) => hist.t[i] < tf[0] - 1e-6);
      hi.forEach((i, k) => {
        const xa = k === 0 ? X(t0) : (X(hist.t[hi[k - 1]]) + X(hist.t[i])) / 2;
        const xb = k === hi.length - 1 ? (X(hist.t[i]) + X(tf[0])) / 2 : (X(hist.t[i]) + X(hist.t[hi[k + 1]])) / 2;
        b += col(xa, xb, [`${fmtMonth(hist.d[i])} · ${M.unit}`, tipLn(C.text, "", `catalogued: ${num(hist.v[i])}`)]);
      });
    }
    tf.forEach((t, i) => {
      const xa = i === 0 ? (hist && hist.t.length > 1 ? (X(hist.t[hist.t.length - 2]) + X(t)) / 2 : X(t0)) : (X(tf[i - 1]) + X(t)) / 2;
      const xb = i === tf.length - 1 ? X(t1) : (X(t) + X(tf[i + 1])) / 2;
      b += col(Math.max(L, xa), xb, [`${i === 0 ? `${fmtDay(S.dates[i])} (today)` : fmtMonth(S.dates[i])} · ${M.unit}`,
        ...show.map((m) => ({ m, v: ser[m][i] })).sort((a, b2) => b2.v - a.v).map(({ m, v }) => tipLn(MODEL_C[m], MODEL_DASH[m], `${MODEL_NAME[m]}: ${fxFmt(v)}`))]);
    });
    return chart(W, H, b, `${M.title}, ${fx.metric === "objects" ? gname(fx.group) : fx.group === "ALL" ? "all pairs" : `pairs involving ${gname(fx.group)}`}, trend models to ${fmtMonth(S.horizon)}`);
  }

  function fxNotes(S, ser, hist) {
    const bt = S.backtest, last = S.dates.length - 1;
    const notes = [];
    if (fx.metric === "objects") {
      notes.push(`Monthly counts rebuilt from launch and decay dates in the ${esc(fmtDay(S.snapshot))} catalogue; each model is fitted on the last 36 months and starts from today's count.`);
      if (hist && hist.v.length > 40) {
        // the last value is today's count; the three before it close the last three full months
        const v = hist.v, e = v.length - 2, d = [v[e - 2] - v[e - 3], v[e - 1] - v[e - 2], v[e] - v[e - 1]];
        const recent = (v[e] - v[e - 3]) / 3, fit = (v[e] - v[e - 36]) / 36;
        const lowest = S.models.every((mm) => ser.damped && ser.damped[last] <= ser[mm][last]);
        notes.push(`Last three full months: ${d.map((x) => signed(x)).join(", ")}, against ${signed(fit)} a month over the 36 months the models are fitted on.` +
          (fit > 0 && recent < 0.5 * fit ? `${lowest ? " The damped trend weighs the latest months most, so it ends lowest." : ""} A slow spell can be a real pause, more deorbits, or recent launches not catalogued yet, and the data alone cannot tell which.` : ""));
      }
    } else {
      notes.push(`Today's engine run (${num(S.window_days * 24)} h window) per group pair, scaled by N(a)·N(b) for the pair's two groups${fx.k === "2" ? " (density squared, k = 2)" : `, raised to k/2 with the fitted k = ${num(S.k_fitted, 2)} ± ${num(S.k_se, 2)}`}. ${fx.group === "ALL" ? "All pairs" : `Pairs involving ${esc(lc(gname(fx.group)))}`}${fx.noSS ? ", without Starlink × Starlink" : ""}.`);
      if (fx.metric === "risk") {
        const ss = S.pairs.find((p) => p.ga === "STARLINK" && p.gb === "STARLINK");
        const ssIn = !fx.noSS && (fx.group === "ALL" || fx.group === "STARLINK");
        const ssShare = ssIn && ss && ser.raw0 > 0 ? ss.pc / ser.raw0 : 0;
        notes.push(`Summed Pc per alert (σ = 1 km per object, hard-body radius from radar cross-section), shown as an index. Today the sum is ${num(ser.raw0, 3)} a day, about ${num(ser.raw0 * 365)} collisions a year if taken literally. That is far above the observed rate: 1 km overstates the position error of operator-tracked satellites, and operators manoeuvre away from their closest approaches.${ssShare > 0.05 ? ` Starlink × Starlink pairs carry ${num(100 * ssShare)}% of the sum; one operator flies both satellites.` : ""} Read the growth, not the level.`);
      }
    }
    if (bt) notes.push(`Backtest: each model refitted on the 36 months to ${esc(fmtMonth(bt.origin))} and run 12 months to ${esc(fmtMonth(bt.end))} (all LEO, ${num(bt.actual_end)} catalogued).`);
    return notes.map((t) => `<p class="note">${t}</p>`).join("");
  }

  function fxBody() {
    const S = FX.S, W = FX.W;
    const ser = fxSeries(S), hist = fxHistory(S);
    const hasPc = S.pairs.some((p) => p.pc != null);
    const pairMetric = fx.metric !== "objects", M = METRICS[fx.metric];
    const last = S.dates.length - 1, bt = S.backtest, wide = W >= 640;
    const bar = `<div class="fxbar"><div class="seg" role="group" aria-label="What to forecast">${Object.entries(METRICS).filter(([k]) => k !== "risk" || hasPc)
      .map(([k, mm]) => `<button type="button" class="btn${fx.metric === k ? " on" : ""}" data-fx-metric="${k}" aria-pressed="${fx.metric === k}">${esc(mm.button)}</button>`).join("")}</div>
      <label>${pairMetric ? "Pairs involving" : "Group"} <select data-fx-group>${["ALL", ...S.groups.filter((g) => g !== "UNKNOWN")]
        .map((g) => `<option value="${g}"${fx.group === g ? " selected" : ""}>${esc(g === "ALL" && pairMetric ? "any group" : gname(g))}</option>`).join("")}</select></label>
      ${pairMetric ? `<label title="One operator flies both satellites and manoeuvres them itself"><input type="checkbox" data-fx-noss${fx.noSS ? " checked" : ""}> Leave out Starlink × Starlink</label>
      <div class="seg" role="group" aria-label="Density exponent"><button type="button" class="btn${fx.k === "2" ? " on" : ""}" data-fx-k="2" aria-pressed="${fx.k === "2"}">k = 2</button><button type="button" class="btn${fx.k === "fit" ? " on" : ""}" data-fx-k="fit" aria-pressed="${fx.k === "fit"}">fitted k = ${num(S.k_fitted, 2)}</button></div>` : ""}</div>`;
    const models = `<div class="fxmodels" role="group" aria-label="Trend models shown">${hist ? `<span>${ln(C.text)}catalogued</span>` : ""}
      ${S.models.map((m) => `<label title="${esc(S.model_notes[m])}"><input type="checkbox" data-fx-model="${m}"${fx.models[m] ? " checked" : ""}>${ln(MODEL_C[m], MODEL_DASH[m])}${MODEL_NAME[m]}</label>`).join("")}</div>`;
    const rows = S.models.map((m) => {
      const v = ser[m][last], b = bt && bt.models[m];
      return `<tr class="${fx.models[m] ? "" : "off"}"><td><span class="mk">${ln(MODEL_C[m], MODEL_DASH[m])}${MODEL_NAME[m]}</span></td><td class="r">${fxFmt(v)}</td><td class="r">×${num(v / Math.max(ser[m][0], 1e-12), 2)}</td>
        <td class="r">${b ? `${num(b.mape_pct, 1)}%` : "—"}</td><td class="r">${b ? `${signed(b.end_error_pct, 1)}%` : "—"}</td>${wide ? `<td class="words">${esc(cap(S.model_notes[m]))}</td>` : ""}</tr>`;
    }).join("");
    const what = fx.metric === "objects" ? gname(fx.group) : `${fx.group === "ALL" ? "all pairs" : `pairs involving ${lc(gname(fx.group))}`}${fx.noSS ? ", without Starlink × Starlink" : ""}`;
    return `${bar}<div class="dct"><b>${esc(M.title)}</b> · ${esc(what)}</div>${models}${fxChart(S, ser, hist, W)}
      <table class="mini${wide ? " fit" : ""}"><thead><tr><th scope="col">Model</th><th scope="col" class="r">${esc(fmtMonth(S.horizon))}${fx.metric === "risk" ? " index" : fx.metric === "objects" ? "" : " a day"}</th><th scope="col" class="r">vs today</th><th scope="col" class="r" title="Mean absolute error over the 12 backtest months, all LEO objects">Backtest error</th><th scope="col" class="r" title="Error after 12 months, all LEO objects">At 12 months</th>${wide ? '<th scope="col" class="words">Assumes</th>' : ""}</tr></thead><tbody>${rows}</tbody></table>
      ${wide ? "" : `<p class="note">Each model assumes: ${S.models.map((m) => `${MODEL_NAME[m].toLowerCase()}, ${esc(S.model_notes[m])}`).join("; ")}.</p>`}
      ${fxNotes(S, ser, hist)}`;
  }

  // ---------------------------------------------------------------- //
  // Forecast tiles. With forecast_series.json: the explorer and the group table. Without it (older
  // analysis output): the population chart with two trends and the close-approach bars.
  function populationChart(f, W) {
    const H = 230, L = 52, R = 104, T = 24, B = 24, base = H - B;
    const hist = f.history, proj = f.projection;
    const tOf = (ym) => { const [y, mo] = ym.split("-").map(Number); return y + (mo - 0.5) / 12; };
    const t0 = tOf(hist.date[0]), t1 = tOf(proj.date[proj.date.length - 1]);
    const ax = axis(Math.max(...hist.total, ...proj.exponential, ...proj.linear));
    const X = (t) => L + ((t - t0) / (t1 - t0)) * (W - L - R), Y = (v) => T + (1 - v / ax.max) * (base - T);
    let b = txt(0, 11, "objects");
    for (let k = 0; k <= ax.n; k++) { const v = k * ax.step; b += gridY(L, R, W, Y(v)) + txt(L - 6, Y(v) + 3.5, tick(v, ax.step), { anchor: "end" }); }
    for (let yr = Math.ceil(t0 / 5) * 5; yr <= t1; yr += 5) b += txt(X(yr), H - 6, String(yr), { anchor: "middle" });
    const line = (ds, vs, color, dash) => `<polyline points="${ds.map((d, i) => `${f1(X(tOf(d)))},${f1(Y(vs[i]))}`).join(" ")}" fill="none" stroke="${color}" stroke-width="2"${dash ? ` stroke-dasharray="${dash}"` : ""}/>`;
    // start the projections at the last observed month so the lines join
    const lastD = hist.date[hist.date.length - 1], lastV = hist.total[hist.total.length - 1];
    b += line([lastD, ...proj.date], [lastV, ...proj.exponential], C.s3, "5 3");
    b += line([lastD, ...proj.date], [lastV, ...proj.linear], C.s2, "5 3");
    b += line(hist.date, hist.total, C.s1, null);
    const end = proj.date.length - 1;
    const lab = [[proj.exponential[end], "exp."], [proj.linear[end], "linear"]].sort((p, q) => q[0] - p[0]);
    const ly = [Y(lab[0][0]), Y(lab[1][0])];
    if (ly[1] - ly[0] < 13) ly[1] = ly[0] + 13;               // keep the two end labels apart
    lab.forEach(([v, n], i) => { b += txt(W - R + 6, ly[i] + 3.5, `${num(v)} ${n}`, { fill: C.text }); });
    b += `<circle cx="${f1(X(tOf(lastD)))}" cy="${f1(Y(lastV))}" r="3" fill="${C.s1}"/>` + txt(X(tOf(lastD)) - 6, Y(lastV) - 8, `${num(lastV)} today`, { anchor: "end", fill: C.text });
    const pts = [...hist.date.map((d, i) => [d, [tipLn(C.s1, "", `catalogued: ${num(hist.total[i])}`)]]),
      ...proj.date.map((d, i) => [d, [tipLn(C.s3, "5 3", `exponential trend: ${num(proj.exponential[i])}`), tipLn(C.s2, "5 3", `linear trend: ${num(proj.linear[i])}`)]])];
    // one hover column per quarter of history and per month of the projection
    const keep = pts.filter(([d], i) => i >= hist.date.length || i % 3 === 0);
    keep.forEach(([d, lines], i) => {
      const x = X(tOf(d)), xa = i ? (X(tOf(keep[i - 1][0])) + x) / 2 : L, xb = i < keep.length - 1 ? (x + X(tOf(keep[i + 1][0]))) / 2 : W - R;
      b += `<rect class="hit" x="${f1(xa)}" y="${T}" width="${f1(Math.max(0.5, xb - xa))}" height="${base - T}" fill="transparent"${tipAttr([`${fmtMonth(d)} · objects`, ...lines])}/>`;
    });
    return chart(W, H, b, `LEO population since ${hist.date[0].slice(0, 4)} with linear and exponential trends to ${fmtMonth(f.horizon)}`);
  }

  // One mark per model: its own shape as well as its colour.
  function modelMark(m, x, y) {
    const c = MODEL_C[m], st = ` fill="${c}" stroke="${C.panel}" stroke-width="1"`;
    if (m === "linear") return `<circle cx="${x}" cy="${y}" r="4.5"${st}/>`;
    if (m === "exponential") return `<path d="M${x},${y - 5.5}l5.5,5.5l-5.5,5.5l-5.5,-5.5z"${st}/>`;
    if (m === "quadratic") return `<path d="M${x},${y - 5}l5.5,9.5h-11z"${st}/>`;
    return `<rect x="${x - 4}" y="${y - 4}" width="8" height="8"${st}/>`;
  }
  // Change in objects per group between today and the horizon: a line across the models' range, a mark per model.
  function changeChart(S, groups, ch, W, label) {
    const rowH = 30, T = 4, B = 36, R = 26, last = S.dates.length - 1;
    const L = Math.min(Math.round(W * 0.4), Math.max(...groups.map((g) => gname(g).length)) * CH + 22);
    const all = groups.flatMap((g) => S.models.map((m) => ch(m, g)));
    const step = axis(Math.max(Math.max(0, ...all) - Math.min(0, ...all), 1e-9)).step;
    // the axis runs from the first tick at or below the data to the first tick at or above it
    const lo = Math.floor(Math.min(0, ...all) / step + 1e-9) * step, hi = Math.max(lo + step, Math.ceil(Math.max(0, ...all) / step - 1e-9) * step);
    const base = T + groups.length * rowH, H = base + B;
    const X = (v) => L + ((v - lo) / (hi - lo)) * (W - L - R);
    const lab = (v) => (v > 0 ? "+" : v < 0 ? "−" : "") + tick(Math.abs(v), step);
    let b = "";
    for (let k = 0; lo + k * step <= hi + step * 1e-6; k++) {
      const v = lo + k * step, zero = Math.abs(v) < step / 1e6;
      b += `<line x1="${f1(X(v))}" x2="${f1(X(v))}" y1="${T}" y2="${base}" stroke="${zero ? C.faint : C.grid}"/>` + txt(f1(X(v)), base + 15, lab(zero ? 0 : v), { anchor: "middle" });
    }
    b += txt(L + (W - L - R) / 2, H - 5, "change in objects", { anchor: "middle" });
    groups.forEach((g, i) => {
      const y = T + i * rowH + rowH / 2, v = S.models.map((m) => ch(m, g));
      b += txt(L - 12, y + 4, gname(g), { anchor: "end", fill: C.text });
      b += `<line x1="${f1(X(Math.min(...v)))}" x2="${f1(X(Math.max(...v)))}" y1="${y}" y2="${y}" stroke="${C.faint}" stroke-width="2"/>`;
      // marks that would sit on top of each other are fanned out above and below the line
      const pts = S.models.map((m, k) => ({ m, x: X(v[k]) })).sort((p, q) => p.x - q.x);
      for (let k = 0; k < pts.length;) {
        let e = k + 1;
        while (e < pts.length && pts[e].x - pts[e - 1].x < 8) e++;
        for (let j = k; j < e; j++) b += modelMark(pts[j].m, +f1(pts[j].x), +f1(y + (j - k - (e - k - 1) / 2) * 6.5));
        k = e;
      }
      b += `<rect class="hit" x="0" y="${T + i * rowH}" width="${W}" height="${rowH}" fill="transparent"${tipAttr([`${gname(g)} · change by ${fmtMonth(S.horizon)}`,
        ...S.models.map((m, k) => ({ m, v: v[k] })).sort((p, q) => q.v - p.v).map(({ m, v: x }) => tipLn(MODEL_C[m], MODEL_DASH[m], `${MODEL_NAME[m]}: ${signed(x)} (to ${num(S.population[m][g][last])})`))])}/>`;
    });
    return chart(W, H, b, label);
  }

  function forecastTiles(f, tiles, el) {
    if (f.series && f.series.population) {
      const S = f.series, last = S.dates.length - 1;
      tiles.push({ title: `Forecast to ${fmtMonth(f.horizon)}: objects, detections and collision risk`, full: true, cls: " lead", body: (W) => {
        FX = { el, S, W };
        return `<div class="sub">Choose what to forecast, for which objects, and which trend models to compare. Hover the chart, or focus it and use the arrow keys, for monthly values.</div>
          <div id="fxBody">${fxBody()}</div>`;
      } });
      const groups = S.groups.filter((g) => g !== "UNKNOWN");
      const tot = (mm, i) => S.groups.reduce((a, g) => a + S.population[mm][g][i], 0);
      const row = (name, vals, cls) => `<tr${cls ? ` class="${cls}"` : ""}><td class="nb">${name}</td>${vals.map((v) => `<td class="r">${num(v)}</td>`).join("")}</tr>`;
      tiles.push({ title: `Objects in LEO by group, ${fmtMonth(f.horizon)}`, body: (W) => {
        // room the table needs on one line: the longest name plus, per column, its heading or its widest figure (11.5 px mono, 12 px of padding)
        const heads = ["Today", ...S.models.map((mm) => (mm === "exponential" ? "Exp." : MODEL_NAME[mm]))];
        const colW = (i) => Math.max(heads[i].length * 7.4, ...[...groups.map((g) => (i ? S.population[S.models[i - 1]][g][last] : S.population[S.models[0]][g][0])), i ? tot(S.models[i - 1], last) : tot(S.models[0], 0)].map((v) => num(v).length * 6.95)) + 12;
        const need = Math.max(...groups.map((g) => gname(g).length)) * 6.95 + 12 + heads.reduce((a, _, i) => a + colW(i), 0);
        const short = (g) => { const full = gname(g), s = full.replace(/constellations/i, "const."); return need > W && s !== full ? `<abbr title="${esc(full)}">${esc(s)}</abbr>` : esc(full); };
        const ch = (mm, g) => S.population[mm][g][last] - S.population[mm][g][0];
        const span = groups.map((g) => { const v = S.models.map((mm) => ch(mm, g)); return { g, lo: Math.min(...v), hi: Math.max(...v) }; });
        // the group that adds the most under each model, and the group the models disagree on most
        const lead = S.models.map((mm) => groups.reduce((bg, g) => (ch(mm, g) > ch(mm, bg) ? g : bg), groups[0]));
        const top = lead.every((g) => g === lead[0]) ? span.find((x) => x.g === lead[0]) : null;
        const wide = span.reduce((p, x) => (x.hi - x.lo > p.hi - p.lo ? x : p), span[0]);
        const down = span.filter((x) => x.hi < 0).map((x) => gname(x.g));
        const take = [top && top.lo > 0 ? `${esc(gname(top.g))} adds the most objects under every model: ${signed(top.lo)} to ${signed(top.hi)}.` : "The models do not agree on which group grows most.",
          wide.hi > wide.lo ? (top && wide.g === top.g ? "It is also the group the models differ on most." : `The models differ most on ${esc(lc(gname(wide.g)))}: ${signed(wide.lo)} to ${signed(wide.hi)}.`) : "",
          down.length ? `${esc(down.join(" and "))} ${down.length > 1 ? "shrink" : "shrinks"} under every model.` : ""].filter(Boolean).join(" ");
        return `<div class="sub">Today and each model at the end of ${esc(fmtMonth(f.horizon))}. Analyst objects (temporary catalogue numbers) are left out.</div>
        <table class="mini"><thead><tr><th scope="col">Group</th><th scope="col" class="r">Today</th>${S.models.map((mm) => `<th scope="col" class="r">${mm === "exponential" ? "Exp." : MODEL_NAME[mm]}</th>`).join("")}</tr></thead><tbody>
        ${groups.map((g) => row(short(g), [S.population[S.models[0]][g][0], ...S.models.map((mm) => S.population[mm][g][last])])).join("")}
        ${row("All LEO", [tot(S.models[0], 0), ...S.models.map((mm) => tot(mm, last))], "total")}</tbody></table>
        <div class="dct"><b>Change from today to ${esc(fmtMonth(f.horizon))}</b> · one mark per model</div>
        ${legend(S.models.map((mm) => [`<svg width="12" height="12" aria-hidden="true">${modelMark(mm, 6, 6)}</svg>`, MODEL_NAME[mm]]))}
        ${changeChart(S, groups, ch, W, `Change in objects from today to ${fmtMonth(f.horizon)} by group, one mark per trend model`)}
        <p class="take">${take}</p>
        <p class="note">Net additions per year in the linear fit: ${groups.map((g) => `${esc(lc(gname(g)))} ${f.trend && f.trend[g] ? signed(f.trend[g].net_per_year) : "—"}`).join(" · ")}.</p>`;
      } });
    } else {
      const cpd = f.close_approaches_per_day;
      // analyst objects have no launch history; "unknown" is a handful of unassigned payloads
      const groups = Object.keys(f.leo_2028 || {}).filter((g) => g !== "ANALYST" && g !== "UNKNOWN");
      if (f.history && f.projection) tiles.push({ title: `Forecast to ${fmtMonth(f.horizon)}: LEO population`, full: true, cls: " lead", body: (W) => `
        <div class="sub">Objects in LEO per month, rebuilt from launch and decay dates in the ${esc(fmtDay(f.snapshot))} catalogue (analyst objects excluded), then extended to ${esc(fmtMonth(f.horizon))} with linear and exponential trends fitted on the last ${f.fit_months} months.</div>
        ${legend([[ln(C.s1), "catalogued"], [ln(C.s2, "5 3"), "linear trend"], [ln(C.s3, "5 3"), "exponential trend"]])}
        ${populationChart(f, W)}
        <table class="mini${W >= 640 ? " fit" : ""}"><thead><tr><th scope="col">Group</th><th scope="col" class="r">Today</th><th scope="col" class="r">${esc(fmtMonth(f.horizon))} linear</th><th scope="col" class="r">${esc(fmtMonth(f.horizon))} exp.</th><th scope="col" class="r">Net / year</th><th class="words"></th></tr></thead><tbody>
        ${groups.map((g) => `<tr><td>${esc(gname(g))}</td><td class="r">${num(f.leo_today[g])}</td><td class="r">${num(f.leo_2028[g].linear)}</td><td class="r">${num(f.leo_2028[g].exponential)}</td><td class="r">${f.trend && f.trend[g] ? signed(f.trend[g].net_per_year) : "—"}</td><td class="words"></td></tr>`).join("")}</tbody></table>` });
      if (cpd && f.density_exponent) tiles.push({ title: "Close approaches under 1 km per day", body: (W) => `
        <div class="sub">Encounters scale with density in each 25 km shell as density<sup>k</sup>, k = ${num(f.density_exponent.k, 2)} ± ${num(f.density_exponent.k_se, 2)} (fitted on today's run, ${f.density_exponent.shells} shells). Bars use k = 2; the fitted k is in brackets.</div>
        ${hbars([
          { label: "Today", value: cpd.today_lt1km_per_day, color: C.s1 },
          { label: `${fmtMonth(f.horizon)}, linear`, value: cpd.y2028_linear_lt1km_per_day, color: C.s2, note: `(${num(cpd.y2028_linear_fitted_k_lt1km_per_day)})` },
          { label: `${fmtMonth(f.horizon)}, exponential`, value: cpd.y2028_exponential_lt1km_per_day, color: C.s3, note: `(${num(cpd.y2028_exponential_fitted_k_lt1km_per_day)})` },
        ], W, `Close approaches under 1 km per day, today and ${fmtMonth(f.horizon)}`, (v) => num(v))}
        ${f.pairs && f.pairs.length ? `<p class="note">Largest pair today: ${esc(lc(f.pairs[0].pair))}, ${num(f.pairs[0].today_lt1km_per_day)} a day.</p>` : ""}` });
    }
  }

  function boidsTile(bd) {
    const names = Object.keys(bd.scenarios);
    const lab = (n) => ({ today: "Today", "2028_linear": "2028 linear", "2028_exponential": "2028 exp." }[n] || n.replace(/_/g, " "));
    const row = (k) => names.map((n) => `<td class="r">${num1(bd.scenarios[n][k])}</td>`).join("");
    return { title: "Avoidance layer (boids), today vs 2028", grow: true, body: (W, extra = 0) => `
      <div class="sub">${esc(cap(bd.model || "behavioural what-if"))}. Payloads steer with separation, alignment and cohesion on their shell; debris never steers. A what-if, not a manoeuvre plan.</div>
      <div class="dct"><b>Close passes under 1 km per day</b></div>
      ${legend([[sq(C.faint), "no steering"], [sq(C.s1), "steering"]])}
      ${hbars(names.flatMap((n, i) => {
        const off = bd.scenarios[n].close_passes_per_day_off, on = bd.scenarios[n].close_passes_per_day_on;
        const cut = off > 0 ? `${on <= off ? "−" : "+"}${num(Math.abs(100 * (1 - on / off)))}%` : "";
        const tip = [`${lab(n)} · close passes under 1 km a day`, tipSq(C.faint, `no steering: ${num1(off)}`), tipSq(C.s1, `steering: ${num1(on)}${cut ? ` (${cut})` : ""}`)];
        return [{ label: `${lab(n)}, no steering`, value: off, color: C.faint, tip, gap: i ? 8 : 0 },
          { label: `${lab(n)}, steering`, value: on, color: C.s1, note: cut, tip }];
      }), W, "Close passes under 1 km per day with and without steering, today and 2028", num1, 24 + Math.min(16, Math.floor(extra / (2 * names.length))))}
      <table class="mini"><thead><tr><th scope="col">Per day</th>${names.map((n) => `<th scope="col" class="r">${esc(lab(n))}</th>`).join("")}</tr></thead><tbody>
      <tr><td>Agents</td>${row("agents")}</tr>
      <tr><td>Manoeuvres</td>${row("manoeuvres_per_day")}</tr>
      <tr><td title="Sum of |steering acceleration| x time: kinematic effort of free sideways steering, not a burn plan">Steering effort, m/s*</td>${row("total_dv_m_s_per_day")}</tr>
      <tr><td>Unavoidable passes</td>${row("unavoidable_passes_per_day")}</tr></tbody></table>
      ${bd.calibration ? `<p class="note"><b>Calibration.</b> Without steering, the 2D shells give ${num(bd.calibration.ratio_boids_to_engine_same_shell, 1)}× the engine's 3D rate of sub-1 km encounters for the same objects (${num(bd.calibration.boids_baseline_close_passes_per_day)} vs ${num(bd.calibration.engine_alerts_lt1km_per_day_same_shell_agents)} a day): flattening a 25 km shell onto one sphere merges sub-shells that never meet in 3D. Read the ratios (steering on vs off, today vs 2028), not the absolute counts.</p>` : ""}
      <p class="note">Unavoidable: at least one side cannot steer. *Kinematic steering effort on a 2D shell, far above what real thrusters deliver; it shows how much steering the rules ask for, not a Δv budget.</p>` };
  }

  function pcTile(p) {
    const cdm = p.cdm && p.cdm.length ? p.cdm : null;
    const best = cdm && (cdm.find((r) => r.best_fit) || cdm[0]);
    // the ratio column in one notation: plain numbers with the same decimals when every value sits between 0.01 and 1000, otherwise all as powers of ten
    const rs = (cdm || []).map((r) => Math.abs(parseFloat(r.ratio_median))).filter((a) => isFinite(a) && a > 0);
    const plain = rs.every((a) => a >= 0.01 && a < 1000), low = Math.min(...rs, 1000), rd = low >= 100 ? 0 : low >= 10 ? 1 : low >= 1 ? 2 : low >= 0.1 ? 3 : 4;
    const ratio = (v) => {
      const x = parseFloat(v);
      if (!isFinite(x)) return esc(v);
      return plain ? num(x, rd) : sci(x, 2);
    };
    // with the CDM comparison the tile takes a full row: summary on the left, comparison on the right
    return { title: "Collision probability (Pc)", full: !!cdm, low: !cdm, body: (W) => `<div class="split${cdm && W >= 760 ? " two" : ""}"><div>
      <div class="sub">2D Pc per alert with an assumed position error of σ = ${p.sigma_km} km per object (public TLEs carry no covariance) and a combined hard-body radius of ${num(p.hbr_m_range[0], 1)}–${num(p.hbr_m_range[1], 1)} m from the radar cross-section class. Indicative, not operational.</div>
      <div class="kpis three">
        ${kpi(num(p.ge_1e4), "alerts with Pc ≥ 10⁻⁴", "a common manoeuvre threshold")}
        ${kpi(num(p.ge_1e5), "alerts with Pc ≥ 10⁻⁵", "")}
        ${kpi(sci(p.max_pc), "highest Pc", "")}</div>
      <p class="note">${num(p.alerts)} alerts scored. Select an encounter on the globe to see its Pc.</p></div>
      ${cdm ? `<div><div class="dct first"><b>Against the public CDMs</b></div>
        <div class="sub">${num(best.matched_encounters)} encounters in this run match a public conjunction data message (${num(best.cdm_pc_positive)} with a Pc above 0). Ratio = our Pc / CDM Pc, for each assumed σ.</div>
        <table class="mini tight"><thead><tr><th scope="col" class="asis">σ (KM)</th><th scope="col" class="r">Compared</th><th scope="col" class="r">Median ratio</th><th scope="col" class="r" title="Spearman rank correlation between our Pc and the CDM Pc">Spearman</th><th scope="col" class="r" title="Root mean square of log10(our Pc / CDM Pc)">RMS log₁₀ error</th><th scope="col" class="r" title="CDM Pc values above the highest Pc any isotropic σ gives with our miss distance and hard-body radius">CDM above our max</th></tr></thead><tbody>
        ${cdm.map((r) => `<tr${r.best_fit ? ' class="total"' : ""}><td>${r.sigma_km}${r.best_fit ? ' <span class="dtag">best fit</span>' : ""}</td><td class="r">${num(r.compared)}</td><td class="r">${ratio(r.ratio_median)}</td><td class="r">${num(r.spearman_rho, 2)}</td><td class="r">${num(r.rms_log10_error, 2)}</td><td class="r">${num(r.cdm_pc_above_our_pc_max)}</td></tr>`).join("")}</tbody></table>
        <p class="note">${num(best.cdm_pc_above_our_pc_max)} of ${num(best.compared)} CDM Pc values are above the highest Pc that any isotropic σ gives with our miss distance and hard-body radius${best.cdm_pc_above_our_pc_max > best.compared / 2 ? ", so no single assumed σ reproduces them" : ""}. ${Math.abs(best.spearman_rho) < 0.3 ? "The rankings do not agree either (Spearman near 0). " : ""}CDMs use special-perturbations orbits and real covariances.</p></div>` : ""}</div>` };
  }

  function validationTile(checks) {
    const counts = {};
    checks.forEach((c) => (counts[c.status] = (counts[c.status] || 0) + 1));
    const order = ["FAIL", "WARN", "INFO", "PASS", ...Object.keys(counts).filter((s) => !STATUS[s])];
    return { title: "Data validation", full: true, body: (W) => `
      <div class="sub">Every check in pipeline/pg/03_validation.sql for this run. FAIL is an error, WARN a known and explained deviation, INFO has no agreed tolerance to judge it by. The checks are listed in the order of the file.</div>
      <div class="legend">${order.filter((s) => counts[s]).map((s) => chip(s, `${counts[s]} ${s}`)).join("")}</div>
      <div class="chks${W >= 760 ? " cols" : ""}" role="list">${checks.map((c) => `<div class="chk" role="listitem">${chip(c.status)}<div><b>${esc(c.id)}</b> ${esc(cap(c.title))}</div><div class="det">${checkDetail(c)}</div></div>`).join("")}</div>` };
  }

  // ---------------------------------------------------------------- //
  // Tooltip, keyboard and controls. #dash persists across renders, so it is wired once.
  function tipHtml(s) {
    return s.split("\n").map((line, i) => {
      const mk = /^\[\[(#[0-9a-fA-F]{6})(?:,([\d ]*))?\]\](.*)$/.exec(line);
      if (!mk) return `<div${i === 0 ? ' class="th"' : ""}>${esc(line)}</div>`;
      return `<div>${mk[2] != null ? ln(mk[1], mk[2]) : sq(mk[1])}${esc(mk[3])}</div>`;
    }).join("");
  }
  function showTip(el, target, x, y) {
    const tip = el.querySelector(".dtip");
    if (!tip) return;
    if (!target) { tip.style.display = "none"; return; }
    if (tip._for !== target) { tip.innerHTML = tipHtml(target.getAttribute("data-tip")); tip._for = target; }
    tip.style.display = "block";
    // right of and below the pointer, and inside the chart it belongs to: it never lies on the text under or
    // beside the chart, nor on the legend and controls above it. Where it would leave the chart it goes to the
    // other side of the pointer; if neither side has room it is held at the chart's edge. The dashboard's own
    // edges (sticky header and source line) bound it last.
    const w = tip.offsetWidth, h = tip.offsetHeight, box = el.getBoundingClientRect();
    const head = el.querySelector(".dhead"), foot = el.querySelector(".dfoot");
    const x0 = box.left + 4, x1 = box.left + el.clientWidth - 4;
    const y0 = (head ? head.getBoundingClientRect().bottom : box.top) + 4, y1 = (foot ? foot.getBoundingClientRect().top : box.bottom) - 4;
    const ch = target.closest(".chart"), c = ch ? ch.getBoundingClientRect() : { left: x0, right: x1, top: y0, bottom: y1 };
    const left = x + 14 + w <= c.right ? x + 14 : x - 14 - w >= c.left ? x - 14 - w : Math.max(c.left, c.right - w);
    const top = y + 16 + h <= c.bottom ? y + 16 : y - 12 - h >= c.top ? y - 12 - h : Math.max(c.top, c.bottom - h);
    tip.style.left = `${Math.max(x0, Math.min(x1 - w, left))}px`;
    tip.style.top = `${Math.max(y0, Math.min(y1 - h, top))}px`;
  }
  // what the tooltip shows, as one sentence for a screen reader
  const tipText = (s) => s.split("\n").map((line) => line.replace(/^\[\[[^\]]*\]\]/, "")).join(", ");
  function focusKey(a, el) {
    if (!a || a === el || !el.contains(a)) return a === el ? "self" : null;
    if (a.id) return `#${a.id}`;
    const k = a.dataset && Object.keys(a.dataset)[0];
    return k ? `[data-${k.replace(/[A-Z]/g, (c) => "-" + c.toLowerCase())}="${a.dataset[k]}"]` : null;
  }
  function refocus(el, keyOf) {
    if (!keyOf) return;
    const t = keyOf === "self" ? el : el.querySelector(keyOf);
    if (t) t.focus({ preventScroll: true });
  }
  function fxRedraw() {
    const body = FX && FX.el.querySelector("#fxBody");
    if (!body) return;
    const k = focusKey(document.activeElement, FX.el);
    showTip(FX.el, null);
    body.innerHTML = fxBody();
    refocus(FX.el, k);
  }
  let LAST = null;                                   // the data of the last render, for controls that redraw everything

  function wire(el) {
    if (el.dataset.dashWired) return;
    el.dataset.dashWired = "1";
    el.addEventListener("click", (e) => {
      const b = e.target.closest && e.target.closest("[data-fx-metric],[data-fx-k],[data-shell-scale],[data-go]");
      if (!b) return;
      if (b.dataset.go) {
        const sec = el.querySelector(`#${b.dataset.go}`), head = el.querySelector(".dhead");
        if (sec) { el.scrollTop = sec.offsetTop - (head ? head.offsetHeight : 0) - 8; sec.focus({ preventScroll: true }); }
      } else if (b.dataset.shellScale) {
        ui.shellLog = b.dataset.shellScale === "log";
        if (LAST) render(el, LAST);
      } else if (FX) {
        if (b.dataset.fxMetric) fx.metric = b.dataset.fxMetric;
        if (b.dataset.fxK) fx.k = b.dataset.fxK;
        fxRedraw();
      }
    });
    el.addEventListener("change", (e) => {
      const t = e.target;
      if (!FX) return;
      if (t.matches("[data-fx-group]")) fx.group = t.value;
      else if (t.matches("[data-fx-noss]")) fx.noSS = t.checked;
      else if (t.matches("[data-fx-model]")) fx.models[t.dataset.fxModel] = t.checked;
      else return;
      fxRedraw();
    });
    el.addEventListener("mousemove", (e) => {
      const t = e.target.closest && e.target.closest("[data-tip]");
      showTip(el, t, e.clientX, e.clientY);
    });
    el.addEventListener("mouseleave", () => showTip(el, null));
    el.addEventListener("scroll", () => showTip(el, null), { passive: true });
    // a focused chart reads out its values one by one with the arrow keys
    const step = (ch, to) => {
      const hits = ch.querySelectorAll("[data-tip]");
      if (!hits.length) return;
      const cur = ch.querySelector(".kb"), i = Math.max(0, Math.min(hits.length - 1, to(cur ? [...hits].indexOf(cur) : -1, hits.length)));
      if (cur) cur.classList.remove("kb");
      hits[i].classList.add("kb");
      const r = hits[i].getBoundingClientRect();
      showTip(el, hits[i], r.left + r.width / 2, r.top + Math.min(r.height / 2, 12));
      const live = el.querySelector("#dashLive");          // the picture changed; say the values too
      if (live) live.textContent = tipText(hits[i].getAttribute("data-tip"));
    };
    el.addEventListener("keydown", (e) => {
      const t = e.target, ch = t.closest && t.closest(".chart");
      if (ch && t === ch && ["ArrowRight", "ArrowLeft", "Home", "End"].includes(e.key)) {
        e.preventDefault();
        e.stopPropagation();                         // the console uses the arrows for the clock
        step(ch, (i, n) => (e.key === "Home" ? 0 : e.key === "End" ? n - 1 : e.key === "ArrowRight" ? i + 1 : i < 0 ? n - 1 : i - 1));
      } else if ((e.key === " " || e.key === "Enter") && t.tagName === "BUTTON") {
        e.stopPropagation();                         // space on a dashboard button is not play/pause
      } else if (e.key === "Escape" && (t.tagName === "INPUT" || t.tagName === "SELECT")) {
        const close = el.querySelector("#dashClose");  // the console ignores keys typed in a control
        if (close) close.click();
      }
    });
    el.addEventListener("focusout", (e) => {
      const ch = e.target.closest && e.target.closest(".chart");
      if (!ch) return;
      const cur = ch.querySelector(".kb");
      if (cur) cur.classList.remove("kb");
      showTip(el, null);
    });
  }

  // ---------------------------------------------------------------- //
  // Rows of a section: full tiles take a row; the others share rows evenly, so no row has a hole.
  function layout(items, cols, gw, ids) {
    const track = (gw - 11 * GAP) / 12, out = [];
    let run = [];
    const flush = () => {
      // the low tiles (a table, a row of figures) go last at every width, so the reading order does not depend on the
      // window, and in rows of their own, so none is stretched to the height of a tile with two charts. The chart
      // tiles go at most three to a row: four of unequal height side by side leave holes under the shorter ones.
      for (const part of [run.filter((t) => !t.low), run.filter((t) => t.low)]) {
        const rows = Math.ceil(part.length / (part[0] && part[0].low ? cols : Math.min(cols, 3)));
        for (let r = 0, i = 0; r < rows; r++) {
          const k = Math.floor(part.length / rows) + (r < part.length % rows ? 1 : 0);
          for (let j = 0; j < k; j++) out.push([part[i++], 12 / k]);
        }
      }
      run = [];
    };
    items.forEach((it) => { if (it.full) { flush(); out.push([it, 12]); } else run.push(it); });
    flush();
    return out.map(([it, span]) => {
      const id = `dt${ids.n++}`, W = Math.floor(span * track + (span - 1) * GAP - TILE_PAD);
      if (it.grow) ids.grow[id] = { it, W };
      return `<section class="tile${it.cls || ""}" style="grid-column:span ${span}" aria-labelledby="${id}"><h4 id="${id}">${esc(it.title)}</h4>${it.body(W)}</section>`;
    }).join("");
  }

  function render(el, D) {
    const d = D.dash || {}, m = D.meta || {};
    LAST = D;
    const act = document.activeElement, keep = focusKey(act, el);
    const opening = !act || (!el.contains(act) && !/^(INPUT|SELECT|TEXTAREA)$/.test(act.tagName));
    // chart widths follow the grid: as many columns of at least MINW as fit, 12 px gaps
    const gw = Math.max(300, (el.clientWidth || 1000) - 2 * PADX);
    const cols = Math.max(1, Math.min(4, Math.floor((gw + GAP) / (MINW + GAP))));
    FX = null;
    const secs = [];
    const fc = [];
    if (d.forecast) forecastTiles(d.forecast, fc, el);
    if (d.boids && d.boids.scenarios && Object.keys(d.boids.scenarios).length) fc.push(boidsTile(d.boids));
    if (fc.length) secs.push({ id: "dsFuture", nav: d.forecast ? "Forecast 2028" : "Avoidance", title: d.forecast ? `Outlook to ${fmtMonth(d.forecast.horizon)}` : "Avoidance layer",
      sub: d.forecast && d.forecast.snapshot ? `trend models fitted on the ${fmtDay(d.forecast.snapshot)} catalogue` : "", tiles: fc });
    const run = [];
    if (d.overview) overviewTiles(d.overview, m, run);
    if (d.shells) run.push(shellTile(d.shells, m));
    if (d.pc) run.push(pcTile(d.pc));
    if (run.length) secs.push({ id: "dsRun", nav: "This run", title: "This run",
      sub: [m.hours ? `${num(m.hours)} h window${m.start_ms ? ` from ${fmtUtc(m.start_ms)}` : ""}` : "", m.screened_objects ? `${num(m.screened_objects)} objects screened` : ""].filter(Boolean).join(" · "), tiles: run });
    if (d.validation && d.validation.length) secs.push({ id: "dsChecks", nav: "Data checks", title: "Data checks", sub: `${d.validation.length} checks on the database load and this run`, tiles: [validationTile(d.validation)] });
    if (!secs.length) secs.push({ id: "dsNone", nav: "", title: "", sub: "", tiles: [{ title: "No dashboard data", full: true,
      body: () => `<div class="sub">Build the page with <code>python console.py --from-db</code> to include the forecast, validation, Pc and avoidance results.</div>` }] });
    const ids = { n: 0, grow: {} };
    const nav = secs.length > 1 ? `<nav aria-label="Dashboard sections">${secs.map((s) => `<button type="button" class="btn" data-go="${s.id}">${esc(s.nav)}</button>`).join("")}</nav>` : "";
    el.setAttribute("role", "region");
    el.setAttribute("aria-label", "Dashboard");
    el.tabIndex = -1;
    el.innerHTML = `<div class="dhead${gw < 640 ? " narrow" : ""}"><h2><b>Dashboard</b>${m.run_id ? ` · run ${esc(m.run_id)}` : ""}${m.snapshot_id ? ` · snapshot ${esc(m.snapshot_id)}` : ""}${m.screening_speed_km_s ? ` · screening ${num(m.screening_speed_km_s)} km/s` : ""}</h2>
      ${nav}<button type="button" class="btn" id="dashClose" title="Close the dashboard (Esc or D)">Close</button></div>
      ${secs.map((s) => `<section class="sec" id="${s.id}" tabindex="-1"${s.title ? ` aria-label="${esc(s.title)}"` : ""}>${s.title ? `<h3 class="sech"><span>${esc(s.title)}</span>${s.sub ? `<small>${esc(s.sub)}</small>` : ""}</h3>` : ""}
        <div class="grid">${layout(s.tiles, cols, gw, ids)}</div></section>`).join("")}
      <div class="dfoot">Orbital data: U.S. Space Command, via Space-Track.org</div>
      <div class="dtip" role="tooltip"></div>
      <div class="vh" id="dashLive" aria-live="polite" aria-atomic="true"></div>`;
    // A tile that ends above the bottom of its row gives the spare height to its charts, so the row ends level.
    // Measured for all tiles first, then drawn, so one tile's new height cannot change another's measure.
    Object.entries(ids.grow).map(([id, g]) => {
      const tile = el.querySelector(`#${id}`).parentNode, last = tile.lastElementChild;
      const spare = Math.floor(tile.getBoundingClientRect().bottom - last.getBoundingClientRect().bottom - parseFloat(getComputedStyle(tile).paddingBottom) - 1);
      return { tile, g, spare: Math.min(spare, 240) };
    }).filter((x) => x.spare >= 8).forEach(({ tile, g, spare }) => { tile.innerHTML = tile.firstElementChild.outerHTML + g.it.body(g.W, spare); });
    wire(el);
    if (opening) el.focus({ preventScroll: true });
    else refocus(el, keep);
  }

  root.Dashboard = { render };
})(typeof self !== "undefined" ? self : this);
