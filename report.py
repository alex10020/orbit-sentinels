"""Evidence report: proof that the engine ran, and what the run found.

The pipeline prints its results to the terminal and scatters them across
``logs/``. This gathers the evidence into one standalone page you can read,
print or hand to someone else:

* **Engine evidence** -- runs a live vectorized SGP4 propagation and reports the
  real NumPy array shapes, dtypes and a sample state vector, so the claim
  "``SatrecArray`` + NumPy" is demonstrated rather than asserted. The closest
  encounters in the alert file are also recomputed from the cached catalogue.
* **Performance** -- where the run's wall-clock time went, per stage.
* **Findings** -- the run's encounters as charts (miss distance, closing speed,
  time, object types, altitude), each with sentences computed from the data.
* **Closest encounters** -- the ranked alert table.
* **CDM validation** (``--with-cdm`` only, private) -- the comparison against
  official 18th Space Defense Squadron messages.

    python report.py --open

Reads ``conjunction_alerts.csv`` and the newest ``logs/run_summary_*.json``.
Every chart is inline SVG written by this file: no chart library, no network.
"""
from __future__ import annotations

import argparse
import glob
import html
import inspect
import json
import math
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

import config
from ingestion import fetch_cdms, load_catalog
from logger import get_logger
from propagation import PropagationEngine, build_time_grid, refine_tca
from validator import parse_cdms, validate

log = get_logger("report")

SOURCE_LINE = "Orbital data: U.S. Space Command, via Space-Track.org"

# How many rows of the closest-encounter table are recomputed live.
RECHECK_LIMIT = 50

# How many times the live SGP4 call is timed; the page reports the fastest.
EVIDENCE_REPEATS = 5

# Two Starlink satellites are "at the same height" when their orbit sizes
# (semi-major axes, from the cached catalogue) differ by less than this.
SAME_HEIGHT_KM = 0.5

# Rows recomputed to see how much of a miss distance is a difference in height.
HEIGHT_SAMPLE = 400

MU_EARTH_KM3_S2 = 398600.4418

CSS = """
:root {
  color-scheme: dark;
  --bg: #04060b; --panel: #0a101c; --panel-2: #0e1626;
  --line: rgba(120,160,210,.16); --line-strong: rgba(120,160,210,.32);
  --text: #dbe6f5; --bright: #f2f6fc; --muted: #8295b0; --faint: #5a6c86;
  --accent: #5cc8ff; --good: #5cffb0;
  --s1: #338ced; --s4: #d28e05; --neutral: #4a5b78; --neutral-2: #2b3850;
  --sev1: #ff4d4f; --sev2: #ff9f40; --sev3: #ffd84d;
  --t-pay: #5cc8ff; --t-rb: #ffb547; --t-deb: #c3cddb; --t-oth: #a78bfa;
  --grid: rgba(120,160,210,.13); --axis: rgba(120,160,210,.40);
  --hatch: #78550f;  /* stripe on Starlink × Starlink bars: --s4 mixed 55:45 with --panel, a darker tone and not a new hue */
  --hit: rgba(140,175,225,.10);
  --sans: -apple-system, "Segoe UI", Inter, Roboto, sans-serif;
  --mono: ui-monospace, "SF Mono", Menlo, Consolas, monospace;
}
* { box-sizing: border-box; }
html { scroll-behavior: smooth; }
body {
  margin: 0; background: var(--bg); color: var(--text);
  font: 15px/1.6 var(--sans); -webkit-font-smoothing: antialiased;
}
.wrap { max-width: 1240px; margin: 0 auto; padding: 0 24px 72px; }
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
code { font-family: var(--mono); font-size: .92em; color: #b9cbe4; }
.num { font-family: var(--mono); }
.eyebrow {
  font-size: 11px; letter-spacing: .14em; text-transform: uppercase;
  color: var(--muted); font-weight: 600;
}

/* header */
header.top { padding: 40px 0 18px; }
header.top h1 {
  margin: 6px 0 10px; font-size: 32px; line-height: 1.15; letter-spacing: -.4px;
  color: var(--bright); font-weight: 700;
}
header.top .lede { margin: 0 0 14px; max-width: 78ch; color: var(--text); font-size: 16px; }
.meta { display: flex; flex-wrap: wrap; gap: 6px 22px; color: var(--muted); font-size: 13px; }
.meta b { color: var(--text); font-weight: 500; font-family: var(--mono); font-size: 12.5px; }
.meta .src { color: var(--text); }
.banner {
  margin: 14px 0 0; padding: 10px 14px; border: 1px solid var(--sev2);
  border-radius: 10px; color: var(--text); font-size: 13.5px; background: rgba(255,159,64,.08);
}
.banner b { color: var(--sev2); }

/* sticky section nav */
nav.toc {
  position: sticky; top: 0; z-index: 20; margin: 0 -24px; padding: 0 24px;
  background: rgba(4,6,11,.92); backdrop-filter: blur(8px);
  border-top: 1px solid var(--line); border-bottom: 1px solid var(--line);
}
nav.toc ol {
  list-style: none; margin: 0; padding: 0; display: flex; flex-wrap: wrap; gap: 0 4px;
}
nav.toc a {
  display: block; padding: 11px 10px 9px; color: var(--muted); font-size: 12.5px;
  letter-spacing: .04em; border-bottom: 2px solid transparent; white-space: nowrap;
}
nav.toc a .n { font-family: var(--mono); color: var(--faint); margin-right: 5px; }
nav.toc a:hover { color: var(--text); text-decoration: none; }
nav.toc a[aria-current="true"] { color: var(--bright); border-bottom-color: var(--accent); }
nav.toc a[aria-current="true"] .n { color: var(--accent); }

/* sections */
section, .fig { scroll-margin-top: calc(var(--nav-h, 45px) + 12px); }
h2 {
  margin: 52px 0 6px; font-size: 21px; color: var(--bright); font-weight: 650;
  padding-bottom: 10px; border-bottom: 1px solid var(--line); letter-spacing: -.1px;
}
h2 .n { font-family: var(--mono); color: var(--accent); font-weight: 500; margin-right: 10px; font-size: 17px; }
h3 { margin: 28px 0 8px; font-size: 15px; color: var(--text); font-weight: 600; }
p { margin: 10px 0; }
p.note, .note { color: var(--muted); font-size: 13.5px; }
p.intro { max-width: 86ch; color: var(--text); }
ul.plain { margin: 8px 0; padding-left: 20px; }
ul.plain li { margin: 5px 0; }

/* stat tiles */
.tiles { display: grid; grid-template-columns: repeat(6, minmax(0, 1fr)); gap: 12px; margin: 18px 0 8px; }
.tiles.four { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.tile {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 13px 15px 12px; min-width: 0;
}
.tile .k { color: var(--muted); font-size: 10.5px; letter-spacing: .09em; text-transform: uppercase; font-weight: 600; }
.tile .v {
  font-family: var(--mono); font-size: 23px; font-weight: 600; color: var(--bright);
  margin-top: 5px; line-height: 1.2; white-space: nowrap;
}
.tile .v small { font-size: 13px; color: var(--muted); font-weight: 500; margin-left: 3px; }
.tile .v.good { color: var(--good); }
.tile .v.warn { color: var(--sev2); }
.tile .s { color: var(--muted); font-size: 12px; margin-top: 4px; line-height: 1.4; overflow-wrap: anywhere; }
.tile.lead { border-color: var(--line-strong); background: var(--panel-2); }

/* cards and figures */
.card {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 16px 20px; margin: 16px 0;
}
.card > h3:first-child { margin-top: 0; }
.fig {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 16px 20px 14px; margin: 16px 0;
  display: grid; grid-template-columns: minmax(0, 1.62fr) minmax(0, 1fr); gap: 4px 30px;
}
.fig > .fhead, .fig > details, .fig > .wide { grid-column: 1 / -1; }
.fig .fhead { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px 12px; margin-bottom: 4px; }
.fig .fno { font-size: 11px; letter-spacing: .12em; text-transform: uppercase; color: var(--accent); font-weight: 600; }
.fig h3 { margin: 0; font-size: 16px; color: var(--bright); }
.fig .shows { color: var(--muted); font-size: 13.5px; margin: 0 0 6px; grid-column: 1 / -1; max-width: 100ch; }
.fig .plot { min-width: 0; }
.fig .plot svg { display: block; width: 100%; height: auto; overflow: visible; }
.fig .read { min-width: 0; font-size: 14px; padding-top: 2px; }
.fig .read .eyebrow { margin: 4px 0 4px; }
.fig .read p { margin: 0 0 10px; }
.fig .read p.cause { color: var(--muted); border-left: 2px solid var(--line-strong); padding-left: 10px; }
.fig .also {
  margin: 10px 0 2px; padding: 10px 14px; border: 1px solid var(--line); border-left: 2px solid var(--accent);
  border-radius: 0 8px 8px 0; background: var(--panel-2); font-size: 13.5px; color: var(--text);
}
.fig .also .eyebrow { margin-bottom: 3px; }
.fig .also p { margin: 0 0 6px; max-width: 132ch; }
.fig .also p:last-child { margin-bottom: 0; }
.fig .also p.gist { color: var(--bright); font-weight: 600; font-size: 1.06em; margin-bottom: 8px; }
.fig .also .two { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 34px; margin-top: 8px; }
.fig .also .two > div { min-width: 0; padding-top: 8px; border-top: 1px solid var(--line); }
.fig .also .two p { max-width: none; }
.fig .also .two b { color: var(--bright); }
.likely { color: var(--muted); font-style: italic; }
.fig .plot .sub { margin: 12px 0 2px; font-size: 12.5px; color: var(--muted); }
.legend { display: flex; flex-wrap: wrap; gap: 4px 18px; font-size: 12.5px; color: var(--text); margin: 2px 0 6px; }
.legend span { display: inline-flex; align-items: center; gap: 7px; }
.sw { width: 11px; height: 11px; border-radius: 2px; display: inline-block; flex: none; }
.sw.oth { background: var(--s1); }
.sw.ss { background: repeating-linear-gradient(135deg, var(--s4) 0 3px, var(--hatch) 3px 4.5px); }
.sw.neutral { background: var(--neutral); } .sw.untimed { background: var(--neutral-2); border: 1px dashed var(--muted); }
.sw.sev1 { background: var(--sev1); } .sw.sev2 { background: var(--sev2); } .sw.sev3 { background: var(--sev3); }
.sw.line { height: 0; width: 18px; border-top: 2px solid var(--s1); border-radius: 0; }
.sw.line.ss { background: none; border-top-color: var(--s4); }
.sw.line.oth { background: none; }
.sw.dash { height: 0; width: 20px; border-top: 2px dashed var(--muted); border-radius: 0; background: none; }
details { margin-top: 8px; border-top: 1px solid var(--line); padding-top: 8px; }
details summary { cursor: pointer; color: var(--muted); font-size: 12.5px; letter-spacing: .03em; }
details summary:hover { color: var(--text); }
details .scroll { max-height: 340px; overflow: auto; }

/* svg chart parts */
svg .grid { stroke: var(--grid); stroke-width: 1; }
svg .axis { stroke: var(--axis); stroke-width: 1; }
svg .ax { font: 11.5px var(--mono); fill: var(--muted); }
svg .axt { font: 12px var(--sans); fill: var(--muted); }
svg .lbl { font: 12.5px var(--sans); fill: var(--text); }
svg .val { font: 11.5px var(--mono); fill: var(--text); }
svg .s-oth { fill: var(--s1); } svg .s-ss { fill: url(#hatch-ss); }  /* hatched: colour is never the only cue */
svg .l-oth { stroke: var(--s1); } svg .l-ss { stroke: var(--s4); }
svg .line { fill: none; stroke-width: 2; stroke-linejoin: round; stroke-linecap: round; }
svg .line.part { stroke-width: 1.8; stroke-dasharray: 5 4; }
svg .dot { stroke: var(--panel); stroke-width: 2; }
svg .ring { fill: var(--panel); stroke-width: 1.8; }
svg .ref { fill: none; stroke: var(--text); stroke-width: 1.5; stroke-dasharray: 6 4; opacity: .85; }
svg .gapband { fill: rgba(120,160,210,.10); stroke: var(--line-strong); stroke-width: 1; stroke-dasharray: 3 3; }
svg .gaplbl { font: 11.5px var(--sans); fill: var(--muted); }
svg .hit { fill: transparent; }
svg .hit:hover { fill: var(--hit); }
.tip {
  position: fixed; z-index: 50; pointer-events: none; background: #101a2c;
  border: 1px solid var(--line-strong); border-radius: 8px; padding: 8px 10px;
  font-size: 12.5px; color: var(--text); box-shadow: 0 8px 24px rgba(0,0,0,.5); max-width: 320px;
}
.tip .th { color: var(--muted); font-size: 11.5px; margin-bottom: 4px; }
.tip .tr { display: flex; align-items: center; gap: 8px; white-space: nowrap; }
.tip .tr b { font-family: var(--mono); font-weight: 600; color: var(--bright); }
.tip .tr i { width: 12px; height: 0; border-top: 2px solid var(--muted); flex: none; }
.tip .tr i.oth { border-color: var(--s1); } .tip .tr i.ss { border-color: var(--s4); }
.tip .tr i.ref { border-top-style: dashed; }

/* segmented bars (one whole split into parts) */
.seg { display: flex; gap: 2px; height: 28px; margin: 10px 0 8px; }
.seg > div {
  min-width: 2px; border-radius: 4px; display: flex; align-items: center;
  padding: 0 8px; font: 600 12px var(--mono); color: #0b0f17; overflow: hidden; white-space: nowrap;
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}
.seg > div.nolabel { padding: 0; }
.seg .sev1 { background: var(--sev1); } .seg .sev2 { background: var(--sev2); } .seg .sev3 { background: var(--sev3); }
.seg .oth { background: var(--s1); color: #fff; } .seg .neutral { background: var(--neutral); color: #fff; }
.seg .untimed {
  background: repeating-linear-gradient(135deg, var(--neutral-2) 0 5px, transparent 5px 8px);
  border: 1px solid var(--neutral);
}

/* funnel */
.funnel { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 0; margin: 12px 0 4px; }
.funnel .step { position: relative; padding: 2px 26px 2px 0; min-width: 0; }
.funnel .step + .step { padding-left: 22px; border-left: 1px solid var(--line); }
.funnel .step:not(:last-child)::after {
  content: "\\2192"; position: absolute; right: -12px; top: 14px; width: 24px; text-align: center;
  color: var(--accent); background: var(--panel); font-size: 20px; line-height: 1.3;
}
.funnel .fv { font: 600 20px var(--mono); color: var(--bright); white-space: nowrap; }
.funnel .fk { font-size: 10.5px; letter-spacing: .09em; text-transform: uppercase; color: var(--muted); font-weight: 600; }
.funnel .fs { font-size: 12.5px; color: var(--muted); line-height: 1.45; margin-top: 3px; }

/* tables */
.scroll { overflow-x: auto; }
table { border-collapse: collapse; width: 100%; font-size: 13px; }
th, td { padding: 7px 10px; text-align: right; border-bottom: 1px solid var(--line); vertical-align: middle; }
th {
  color: var(--muted); font-weight: 600; font-size: 10.5px; letter-spacing: .08em;
  text-transform: uppercase; line-height: 1.35; vertical-align: bottom; border-bottom-color: var(--line-strong);
}
details th { position: sticky; top: 0; background: var(--panel); }
td { font-family: var(--mono); font-size: 12.5px; white-space: nowrap; }
td.l, th.l { text-align: left; }
td.t { font-family: var(--sans); font-size: 13px; white-space: normal; }
td.dim, .dim { color: var(--muted); }
tbody tr:hover td { background: rgba(120,160,210,.05); }
tr.band td {
  text-align: left; font-family: var(--sans); font-size: 12px; color: var(--text);
  background: rgba(120,160,210,.05); letter-spacing: .02em; padding: 6px 10px;
}
tr.band .sw { margin-right: 8px; vertical-align: -1px; }
.bar { display: inline-block; vertical-align: middle; width: 120px; height: 8px; margin-right: 10px; }
.bar i {
  display: block; height: 100%; min-width: 2px; border-radius: 0 3px 3px 0; background: var(--s1);
  -webkit-print-color-adjust: exact; print-color-adjust: exact;
}
.bar.sev1 i { background: var(--sev1); } .bar.sev2 i { background: var(--sev2); } .bar.sev3 i { background: var(--sev3); }
.bar.spd { width: 54px; } .bar.spd i { background: var(--neutral); }
.bar.stage { width: 100%; min-width: 120px; margin: 0; }
td.barcell { width: 34%; }
.ty { display: inline-block; width: 11px; height: 11px; margin-right: 7px; vertical-align: -1px; flex: none; }
.ty.pay { fill: var(--t-pay); } .ty.rb { fill: var(--t-rb); } .ty.deb { fill: var(--t-deb); } .ty.oth { fill: var(--t-oth); }
.obj { font-family: var(--sans); font-size: 13px; color: var(--text); }
.obj .id { font-family: var(--mono); font-size: 11px; color: var(--muted); margin-left: 6px; }
.ok { color: var(--good); } .no { color: var(--sev2); }
.keyline { display: flex; flex-wrap: wrap; gap: 4px 18px; font-size: 12.5px; color: var(--muted); margin: 10px 0 4px; }
.keyline span { display: inline-flex; align-items: center; }
.keyline .ty { margin-right: 6px; }

/* definitions */
.defs { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 36px; margin: 6px 0 0; }
.defs div { padding: 9px 0; border-bottom: 1px solid var(--line); font-size: 14px; }
.defs dt { display: inline; color: var(--bright); font-weight: 600; }
.defs dd { display: inline; margin: 0; color: var(--text); }
.cols2 { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 0 36px; margin: 14px 0 0; font-size: 14px; }
.cols2 > div { min-width: 0; }
.find { list-style: none; margin: 6px 0 0; padding: 0; counter-reset: f; }
.find li {
  position: relative; padding: 9px 0 9px 34px; border-bottom: 1px solid var(--line);
  font-size: 14.5px; max-width: 110ch;
}
.find li:last-child { border-bottom: 0; }
.find li::before {
  counter-increment: f; content: counter(f); position: absolute; left: 0; top: 10px;
  width: 22px; height: 22px; border-radius: 50%; border: 1px solid var(--line-strong);
  font: 600 11.5px/21px var(--mono); text-align: center; color: var(--accent);
}
.find b { color: var(--bright); font-weight: 600; }

pre {
  background: var(--panel); border: 1px solid var(--line); border-radius: 10px;
  padding: 14px 16px; overflow-x: auto; font-size: 12.5px; line-height: 1.55;
  color: #b9cbe4; font-family: var(--mono); margin: 12px 0;
}
footer {
  margin-top: 56px; color: var(--muted); font-size: 12.5px;
  border-top: 1px solid var(--line); padding-top: 16px;
}
footer .src { color: var(--text); }

@media screen {
  svg .dot.s-ss { fill: var(--s4); }  /* the end mark of a line is too small for a pattern */
}
@media (max-width: 1180px) {
  .tiles { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .tiles.four { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
/* A chart is drawn 720 units wide and scales with its column. In the two
   flexible columns above it would shrink below this width from here down, and
   its tick text with it (under 11 px, allowing 17 px for a scrollbar). So the
   chart column is held at 720 px and the text beside it takes what is left. */
@media (max-width: 1255px) {
  .fig { grid-template-columns: 720px minmax(0, 1fr); }
}
/* Below this the text column would be under about 340 px: the chart goes above
   the text, as wide as the card up to 960 px. */
@media (max-width: 1199px) {
  .fig { grid-template-columns: minmax(0, 1fr); }
  .fig .plot svg { max-width: 960px; }
  .fig .read { max-width: 96ch; }
}
/* Where the card is wider than one comfortable line of text, the text runs in
   two columns under the chart and is as wide as the chart. */
@media screen and (min-width: 1081px) and (max-width: 1199px) {
  .fig .read { max-width: 960px; columns: 2; column-gap: 30px; }
  .fig .read .eyebrow { column-span: all; }
  .fig .read p { break-inside: avoid; }
}
@media (max-width: 1080px) {
  #closest th, #closest td { padding: 7px 6px; }
  #closest .bar { width: 64px; margin-right: 8px; }
  #closest .bar.spd, .k-spd { display: none; }
  .fig .also .two { grid-template-columns: minmax(0, 1fr); }
  .fig .also .two > div + div { margin-top: 8px; }
  .funnel .step { padding-right: 20px; }
  .funnel .step + .step { padding-left: 16px; }
  td.barcell { width: 26%; }
}
@media (max-width: 980px) {
  #closest .obj .id, .k-id { display: none !important; }
  #closest td { font-size: 12px; }
  #closest .obj { font-size: 12.5px; }
  #closest th, #closest td { padding: 7px 5px; }
}
@media screen and (max-width: 800px) {
  /* the chart is now narrower than its 720 units: larger axis text keeps the ticks at 11 px down to a 700 px window */
  svg .ax, svg .axt { font-size: 13.5px; }
}
@media screen and (max-width: 860px) {
  /* too narrow for the steps side by side: one column, read top to bottom */
  .funnel { grid-template-columns: minmax(0, 1fr) !important; }
  .funnel .step, .funnel .step + .step { padding: 0 0 18px 36px; border-left: 0; }
  .funnel .step:last-child { padding-bottom: 2px; }
  .funnel .step:not(:last-child)::after { content: "\\2193"; left: 0; right: auto; top: auto; bottom: 4px; }
}
@media (max-width: 760px) {
  .defs, .cols2 { grid-template-columns: minmax(0, 1fr); }
  .cols2 > div + div { margin-top: 14px; }
  .tiles, .tiles.four { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}

@media print {
  :root {
    color-scheme: light;
    --bg: #fff; --panel: #fff; --panel-2: #f5f7fa;
    --line: #d6dbe4; --line-strong: #aab3c2;
    --text: #1b2330; --bright: #0b0f17; --muted: #4a5568; --faint: #6b7686;
    --accent: #0b62c4; --good: #0a7a2a;
    --s1: #2a78d6; --s4: #b87400; --neutral: #7d8797; --neutral-2: #c9cfd9;
    --sev1: #d92c2f; --sev2: #e07a12; --sev3: #d9a800;
    --t-pay: #0b7fc4; --t-rb: #b46a00; --t-deb: #5f6b7a; --t-oth: #6b4fd1;
    --grid: #e3e7ee; --axis: #8d97a6; --hit: transparent; --hatch: #fff;
  }
  @page { size: A4; margin: 14mm 12mm; }
  body { font-size: 11.5pt; }
  .wrap { max-width: none; padding: 0; }
  nav.toc, .tip { display: none !important; }
  header.top { padding: 0 0 10px; }
  /* tighter boxes on paper, so the summary's findings all fit on the first page */
  .card { padding: 12px 16px; margin: 12px 0; }
  .tiles { gap: 10px; margin: 12px 0 6px; }
  .tile { padding: 10px 13px 9px; }
  .find li { padding-top: 6px; padding-bottom: 6px; }
  .find li::before { top: 7px; }
  .find li:last-child { break-before: avoid; }  /* never the last finding alone on a page */
  h2 { margin-top: 26px; break-after: avoid; }
  h2 + p.intro { break-after: avoid; break-inside: avoid; }
  h3, .fhead, .eyebrow { break-after: avoid; }
  code, pre { color: #1b2330; }
  pre { white-space: pre-wrap; overflow: visible; font-size: 9.5pt; break-inside: avoid; }
  .fig { display: block; break-inside: auto; padding: 12px 16px 10px; margin: 10px 0; }
  .fig .fhead, .fig .shows, .fig .legend, .fig .plot .sub { break-after: avoid; }
  .fig .plot { break-after: avoid; }  /* a chart and its "what to take from it" stay on one page */
  .fig .shows, .fig .plot svg, .fig .plot .sub { break-inside: avoid; }
  /* a long explanation box may run on to the next page, but only between its paragraphs */
  .fig .also { background: #f5f7fa; font-size: 9.5pt; }
  .fig .also p, .fig .also .two > div { break-inside: avoid; }
  .fig .also p.gist { break-after: avoid; }
  .fig .also .two { gap: 0 22px; }
  .fig > .scroll { break-after: avoid; }
  .keyline { break-after: avoid; }
  /* charts as wide as the text on paper: a chart moves to the next page together with its take-away text,
     and the room that leaves at the foot of a page is better spent on the chart than left blank */
  .fig .plot svg { max-width: none; margin: 0 auto; }
  .fig .legend { margin: 0 0 2px; }
  .fig .plot .sub { margin: 4px 0 0; }
  .cols2 { display: block; font-size: 10pt; }
  .cols2 > div + div { margin-top: 12px; }
  .cols2 li { break-inside: avoid; }
  .cols2 .eyebrow { break-after: avoid; }
  svg .gapband { fill: #eef1f5; }
  .fig .shows { font-size: 9.5pt; margin-bottom: 2px; }
  .fig .read { columns: 2; column-gap: 26px; font-size: 9.5pt; max-width: none; break-inside: avoid; }
  .fig .read .eyebrow { column-span: all; margin-bottom: 6px; }
  .fig .read p { break-inside: avoid; margin-bottom: 7px; }  /* no paragraph or bordered note cut in two across the columns */
  details:not([open]), .screen-only { display: none; }
  .card, .tile, .tiles, .seg, .funnel, .defs div, .find li, tr { break-inside: avoid; }
  .card:has(.find) { break-inside: auto; }
  .card h3 { break-after: avoid; }
  .tiles { grid-template-columns: repeat(3, minmax(0, 1fr)); }
  .tiles.four { grid-template-columns: repeat(4, minmax(0, 1fr)); }
  .funnel .step:not(:last-child)::after { background: #fff; }
  .funnel .step { padding-right: 16px; }
  .funnel .step + .step { padding-left: 14px; }
  .funnel .fv { font-size: 13pt; } .funnel .fs { font-size: 8.5pt; }
  .scroll, details .scroll { overflow: visible; max-height: none; }
  thead { display: table-header-group; }
  thead, tr.band { break-after: avoid; }  /* no table heading left at the foot of a page */
  table { font-size: 9.5pt; } td { font-size: 9pt; } th, td { padding: 5px 6px; }
  .bar { width: 70px; } .bar.spd, .k-spd, .k-id, #closest .obj .id { display: none !important; }
  .seg > div { color: #0b0f17; } .seg .oth, .seg .neutral { color: #fff; }
  .sw, .bar i { -webkit-print-color-adjust: exact; print-color-adjust: exact; }
  svg .ref { stroke: #1b2330; }
  svg .dot { stroke: #fff; }
  a { color: inherit; }
  .banner { background: #fff7ed; }
}
"""

JS = """
(function () {
  var tip = document.createElement('div');
  tip.className = 'tip'; tip.hidden = true; document.body.appendChild(tip);
  function fill(el) {
    tip.textContent = '';
    el.getAttribute('data-tip').split('|').forEach(function (line, i) {
      var row = document.createElement('div');
      if (i === 0) { row.className = 'th'; row.textContent = line; }
      else {
        var p = line.split('~'); row.className = 'tr';
        var k = document.createElement('i'); k.className = p[0];
        var b = document.createElement('b'); b.textContent = p[1];
        var s = document.createElement('span'); s.textContent = p[2] || '';
        row.appendChild(k); row.appendChild(b); row.appendChild(s);
      }
      tip.appendChild(row);
    });
  }
  var cur = null;
  document.addEventListener('pointermove', function (e) {
    var el = e.target && e.target.closest ? e.target.closest('[data-tip]') : null;
    if (!el) { tip.hidden = true; cur = null; return; }
    if (el !== cur) { fill(el); cur = el; }
    tip.hidden = false;
    var w = tip.offsetWidth, h = tip.offsetHeight;
    var x = e.clientX + 14, y = e.clientY + 14;
    if (x + w > window.innerWidth - 8) x = e.clientX - w - 14;
    if (y + h > window.innerHeight - 8) y = e.clientY - h - 14;
    tip.style.left = Math.max(8, x) + 'px'; tip.style.top = Math.max(8, y) + 'px';
  });
  document.addEventListener('pointerleave', function () { tip.hidden = true; cur = null; });
  window.addEventListener('scroll', function () { tip.hidden = true; cur = null; }, { passive: true });

  var bar = document.querySelector('nav.toc');
  function navh() { if (bar) document.documentElement.style.setProperty('--nav-h', bar.offsetHeight + 'px'); }
  navh(); window.addEventListener('resize', navh);
  var links = Array.prototype.slice.call(document.querySelectorAll('nav.toc a'));
  var secs = links.map(function (a) { return document.getElementById(a.getAttribute('href').slice(1)); });
  function spy() {
    var at = 0, line = (bar ? bar.offsetHeight : 45) + 45;
    secs.forEach(function (s, i) { if (s && s.getBoundingClientRect().top <= line) at = i; });
    if (window.innerHeight + window.scrollY >= document.documentElement.scrollHeight - 4) at = secs.length - 1;
    links.forEach(function (a, i) { a.setAttribute('aria-current', i === at ? 'true' : 'false'); });
  }
  window.addEventListener('scroll', spy, { passive: true });
  window.addEventListener('resize', spy);
  spy();
})();
"""


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def _i(value: float) -> str:
    """Whole number with thousands separators."""
    return f"{int(round(float(value))):,}"


def _pct(part: float, whole: float) -> str:
    """Share as a percentage. The page's one rule: every percentage has one
    decimal; only an exact none or all is written without it."""
    if not whole or part == 0:
        return "0%"
    if part == whole:
        return "100%"
    p = 100.0 * part / whole
    if 0 < p < 0.05:
        return "under 0.1%"
    if p > 99.95:
        return "over 99.9%"
    return f"{p:.1f}%"


def _times(ratio: float) -> str:
    """A ratio for prose: '5.6×', and two decimals close to 1 ('1.06×')."""
    return f"{ratio:.2f}×" if 0.8 <= ratio < 1.3 else f"{ratio:.1f}×"


def _share(part: float, whole: float) -> str:
    """Share of the run to one decimal; a non-zero share never reads as 0.0%."""
    if not whole:
        return "&ndash;"
    p = 100.0 * part / whole
    return "&lt;0.1%" if 0 < p < 0.05 else f"{p:.1f}%"


def _miss(km: float) -> str:
    """Miss distance the way the console shows it: metres under 1 km."""
    return f"{km * 1000:,.0f} m" if km < 1 else f"{km:,.2f} km"


def _num(value: float) -> str:
    """Trim a float for prose: 0.25 -> '0.25', 5.0 -> '5'."""
    return f"{float(value):.2f}".rstrip("0").rstrip(".")


def _dur(seconds: float) -> str:
    seconds = float(seconds)
    if seconds < 90:
        return f"{seconds:.1f} s"
    minutes, rest = divmod(int(round(seconds)), 60)
    return f"{minutes} min {rest:02d} s"


def _hspan(hours: float) -> str:
    """A length of time for prose: '6 h', '95 min', '40 s'."""
    hours = float(hours)
    if hours >= 3 or (hours >= 1 and abs(hours - round(hours)) < 1e-9):
        return f"{_num(hours)} h"
    if hours * 60 >= 1:
        minutes = hours * 60
        return f"{minutes:.0f} min" if minutes >= 10 or abs(minutes - round(minutes)) < 1e-9 else f"{minutes:.1f} min"
    seconds = hours * 3600
    return f"{seconds:.0f} s" if seconds >= 10 else f"{_num(seconds)} s"


def _e(text: object) -> str:
    return html.escape(str(text))


def _tip(head: str, rows: list[tuple[str, str, str]]) -> str:
    """Tooltip payload read by the page script: header | key~value~label ..."""
    clean = lambda s: str(s).replace("|", "/").replace("~", "-")  # noqa: E731
    parts = [clean(head)] + [f"{k}~{clean(v)}~{clean(lab)}" for k, v, lab in rows]
    return _e("|".join(parts))


def _plural(count: float, one: str, many: str | None = None) -> str:
    return one if int(count) == 1 else (many or one + "s")


# --------------------------------------------------------------------------- #
# Section: live engine evidence
# --------------------------------------------------------------------------- #
def engine_evidence(n_objects: int = 2000, n_steps: int = 60) -> dict:
    """Actually run the vectorized engine and capture what it produced."""
    objects = load_catalog(max_objects=n_objects)
    engine = PropagationEngine(objects)
    grid = build_time_grid(hours=n_steps / 60.0, step_minutes=1.0)

    # One call takes a few hundredths of a second, so a single timing swings
    # with whatever else the machine is doing. Time it several times and
    # report the fastest: the run least disturbed by other work.
    timings = []
    for _ in range(EVIDENCE_REPEATS):
        started = time.perf_counter()
        result = engine.propagate(grid)
        timings.append(time.perf_counter() - started)
    elapsed = min(timings)

    vectors = result.n_objects * result.n_steps
    live = np.flatnonzero(result.valid[:, 0])
    sample_index = int(live[0]) if live.size else 0
    position = result.positions[sample_index, 0, :]
    velocity = result.velocities[sample_index, 0, :]
    speeds = np.linalg.norm(result.velocities[live, 0, :], axis=1) if live.size else np.array([])

    transcript = (
        f"engine        = SatrecArray({len(engine)} Satrec objects)\n"
        f"jd  array     = shape {grid.jd.shape}, dtype {grid.jd.dtype}\n"
        f"fr  array     = shape {grid.fr.shape}, dtype {grid.fr.dtype}\n"
        f"\n"
        f"errors, r, v  = sat_array.sgp4(jd, fr)\n"
        f"\n"
        f"errors        = shape {result.valid.shape}, "
        f"{int(np.count_nonzero(result.valid))} of {result.valid.size} "
        f"returned code 0\n"
        f"r (positions) = shape {result.positions.shape}, "
        f"dtype {result.positions.dtype}   # TEME km\n"
        f"v (velocities)= shape {result.velocities.shape}, "
        f"dtype {result.velocities.dtype}   # TEME km/s\n"
        f"\n"
        f"sample object : {engine.names[sample_index]} "
        f"(NORAD {int(engine.norad_ids[sample_index])})\n"
        f"  position r  = [{position[0]:12.4f}, {position[1]:12.4f}, "
        f"{position[2]:12.4f}] km\n"
        f"  velocity v  = [{velocity[0]:12.6f}, {velocity[1]:12.6f}, "
        f"{velocity[2]:12.6f}] km/s\n"
        f"  |r|         = {np.linalg.norm(position):.3f} km "
        f"-> altitude {np.linalg.norm(position) - config.EARTH_RADIUS_KM:.1f} km\n"
        f"  |v|         = {np.linalg.norm(velocity):.4f} km/s "
        f"(circular LEO is ~7.7)\n"
        f"\n"
        f"{vectors:,} state vectors in {elapsed:.3f} s "
        f"= {vectors / elapsed:,.0f} per second\n"
        f"(fastest of {len(timings)} identical calls: "
        f"{', '.join(f'{t:.3f}' for t in timings)} s)"
    )

    return {
        "objects": len(engine),
        "steps": result.n_steps,
        "vectors": vectors,
        "repeats": len(timings),
        "rate": vectors / elapsed if elapsed else 0.0,
        "dtype": str(result.positions.dtype),
        "shape": str(result.positions.shape),
        "median_speed": float(np.median(speeds)) if speeds.size else None,
        "transcript": transcript,
    }


def live_recheck(top: pd.DataFrame, limit: int = RECHECK_LIMIT) -> dict | None:
    """Recompute the closest encounters from the cached catalogue, right now.

    For each of the first ``limit`` rows both objects are propagated again with
    SGP4 and the smallest separation near the listed TCA is searched: +/-30 s at
    0.05 s, then +/-0.06 s around that minimum at 0.1 ms. A row the engine
    refined is *consistent* when the listed miss distance is no smaller than
    this fresh minimum and no larger than the engine's own search step allows:
    its golden-section search stops at ``tolerance_seconds`` wide, so the
    listed time can sit up to half of that from the true minimum, which adds
    at most ``closing speed x tolerance / 2`` of travel.

    Returns ``None`` when the catalogue cannot be loaded; the page then leaves
    the re-check out.
    """
    from sgp4.api import jday

    try:
        by_norad = {o.norad_id: o for o in load_catalog()}
    except Exception as exc:  # no cache and no network: the page still builds
        log.warning("Live re-check skipped: %s", exc)
        return None

    tolerance = float(
        inspect.signature(refine_tca).parameters["tolerance_seconds"].default
    )
    coarse = np.arange(-30.0, 30.0001, 0.05)
    fine = np.arange(-0.06, 0.06001, 0.0001)

    def separation(a, b, jd: float, fr: float, offsets: np.ndarray) -> np.ndarray:
        frs = fr + offsets / 86400.0
        jds = np.full_like(frs, jd)
        err_a, r_a, _ = a.satrec.sgp4_array(jds, frs)
        err_b, r_b, _ = b.satrec.sgp4_array(jds, frs)
        dist = np.linalg.norm(r_a - r_b, axis=1)
        dist[(err_a != 0) | (err_b != 0)] = np.inf
        return dist

    rows: dict[int, dict] = {}
    for idx, row in top.head(limit).iterrows():
        a = by_norad.get(int(row["norad_1"]))
        b = by_norad.get(int(row["norad_2"]))
        if a is None or b is None:
            continue
        try:
            t = datetime.strptime(str(row["tca_utc"]), "%Y-%m-%d %H:%M:%S")
            jd, fr = jday(t.year, t.month, t.day, t.hour, t.minute, t.second)
            d_coarse = separation(a, b, jd, fr, coarse)
            centre = float(coarse[int(np.argmin(d_coarse))])
            d_fine = separation(a, b, jd, fr, centre + fine)
            k = int(np.argmin(d_fine))
            live_km = float(d_fine[k])
        except Exception as exc:
            log.debug("Re-check failed for row %s: %s", idx, exc)
            continue
        if not np.isfinite(live_km):
            continue
        listed = float(row["miss_distance_km"])
        speed = float(row["relative_speed_km_s"])
        refined = bool(row["refined"]) if "refined" in top.columns else False
        slack = 0.001 + speed * 0.0001  # 1 m plus the fine search step
        upper = math.hypot(live_km, speed * tolerance / 2.0) + slack
        rows[idx] = {
            "live_km": live_km,
            "diff_km": listed - live_km,
            "allow_km": speed * tolerance / 2.0,
            "refined": refined,
            "consistent": (live_km - slack <= listed <= upper) if refined else None,
        }

    judged = [r for r in rows.values() if r["consistent"] is not None]
    cache = config.CATALOG_CACHE
    return {
        "rows": rows,
        "asked": min(limit, len(top)),
        "limit": limit,
        "not_asked": max(len(top) - limit, 0),
        "checked": len(rows),
        "judged": len(judged),
        "consistent": sum(1 for r in judged if r["consistent"]),
        "max_abs_diff_km": max((abs(r["diff_km"]) for r in rows.values()), default=None),
        "max_allow_km": max((r["allow_km"] for r in judged), default=None),
        "tolerance_s": tolerance,
        # The catalogue itself, for the checks that need an object's orbit.
        "catalog": by_norad,
        # Orbit size (semi-major axis, km) from each object's mean motion.
        "sma_km": {k: o.semi_major_axis_km for k, o in by_norad.items() if o.semi_major_axis_km > 0},
        "starlink_incl": [
            math.degrees(o.satrec.inclo) for o in by_norad.values()
            if str(o.name).upper().startswith("STARLINK")
        ],
        # Orbital period in minutes: mean motion is stored in radians a minute.
        "starlink_period_min": [
            2.0 * math.pi / o.satrec.no_kozai for o in by_norad.values()
            if str(o.name).upper().startswith("STARLINK") and o.satrec.no_kozai > 0
        ],
        "catalog_saved": (
            datetime.fromtimestamp(cache.stat().st_mtime, timezone.utc)
            if cache.exists() else None
        ),
    }


def height_gap_sample(alerts: pd.DataFrame, mask: np.ndarray, catalog: dict,
                      n_rows: int = HEIGHT_SAMPLE) -> dict | None:
    """How much of a miss distance is a difference in height?

    Takes ``n_rows`` of the rows in ``mask``, evenly spaced through the file,
    propagates both objects again with SGP4 around the listed time (+/-3 s at
    0.01 s) and, at the smallest separation, compares the two distances from
    the Earth's centre. A row is used only when the recomputed miss distance
    is within 0.25 km of the listed one, so the comparison is of the same pass.
    """
    from sgp4.api import jday

    index = np.flatnonzero(mask)
    if index.size < 50:
        return None
    picks = np.unique(np.linspace(0, index.size - 1, min(n_rows, index.size)).round().astype(int))
    offsets = np.arange(-3.0, 3.0001, 0.01)
    gaps, shares = [], []
    for i in index[picks]:
        row = alerts.iloc[int(i)]
        a, b = catalog.get(int(row["norad_1"])), catalog.get(int(row["norad_2"]))
        if a is None or b is None:
            continue
        try:
            t = datetime.strptime(str(row["tca_utc"]), "%Y-%m-%d %H:%M:%S")
            jd, fr = jday(t.year, t.month, t.day, t.hour, t.minute, t.second)
            frs = fr + offsets / 86400.0
            jds = np.full_like(frs, jd)
            err_a, r_a, _ = a.satrec.sgp4_array(jds, frs)
            err_b, r_b, _ = b.satrec.sgp4_array(jds, frs)
        except Exception as exc:
            log.debug("Height sample failed for row %s: %s", i, exc)
            continue
        dist = np.linalg.norm(r_a - r_b, axis=1)
        dist[(err_a != 0) | (err_b != 0)] = np.inf
        k = int(np.argmin(dist))
        if not np.isfinite(dist[k]) or abs(dist[k] - float(row["miss_distance_km"])) > 0.25 or dist[k] <= 0:
            continue
        gap = abs(float(np.linalg.norm(r_a[k]) - np.linalg.norm(r_b[k])))
        gaps.append(gap)
        shares.append(gap / float(dist[k]))
    if len(gaps) < 50:
        return None
    return {
        "asked": int(picks.size), "used": len(gaps),
        "gap_km": float(np.median(gaps)), "share": float(np.median(shares)),
    }


# --------------------------------------------------------------------------- #
# Section: CDM validation (private, --with-cdm only)
# --------------------------------------------------------------------------- #
def cdm_validation(alerts: pd.DataFrame) -> tuple[dict, pd.DataFrame, pd.DataFrame]:
    """Recompute the official-CDM comparison from the alert table."""
    from logger import ConjunctionEvent

    events = [
        ConjunctionEvent(
            tca_utc=row.tca_utc,
            norad_1=int(row.norad_1),
            norad_2=int(row.norad_2),
            name_1=str(row.name_1),
            name_2=str(row.name_2),
            type_1=str(getattr(row, "type_1", "")),
            type_2=str(getattr(row, "type_2", "")),
            miss_distance_km=float(row.miss_distance_km),
            relative_speed_km_s=float(row.relative_speed_km_s),
            altitude_km=float(row.altitude_km),
        )
        for row in alerts.itertuples(index=False)
    ]

    catalog = load_catalog()
    propagated = {o.norad_id for o in catalog}

    stamps = pd.to_datetime(alerts["tca_utc"])
    window_start = stamps.min().to_pydatetime().replace(tzinfo=timezone.utc)
    window_end = stamps.max().to_pydatetime().replace(tzinfo=timezone.utc)

    cdms = parse_cdms(fetch_cdms())
    report = validate(
        events, cdms, propagated,
        window_start=window_start - timedelta(minutes=1),
        window_end=window_end + timedelta(minutes=1),
    )

    matches = pd.DataFrame(report.matches)
    misses = pd.DataFrame(report.misses)
    return report.summary(), matches, misses


def matches_table(matches: pd.DataFrame) -> str:
    if matches.empty:
        return "<p class='note'>No CDM encounters fell inside this run's window.</p>"

    rows = []
    for _, m in matches.iterrows():
        pair = m["pair"]
        names = m["names"]
        rows.append(
            "<tr>"
            f"<td class='l t'>{_e(names[0])} &times; {_e(names[1])}</td>"
            f"<td>{pair[0]} / {pair[1]}</td>"
            f"<td>{_e(m['cdm_tca_utc'])}</td>"
            f"<td>{_e(m['predicted_tca_utc'])}</td>"
            f"<td>{m['tca_residual_minutes'] * 60:.1f} s</td>"
            f"<td>{m['cdm_min_range_km']:.3f}</td>"
            f"<td>{m['predicted_miss_km']:.3f}</td>"
            f"<td>{m['residual_km']:+.3f}</td>"
            f"<td>{m['probability']:.2e}</td>"
            "</tr>"
        )
    return (
        "<div class='scroll'><table><thead><tr>"
        "<th class='l'>Objects</th><th>NORAD</th>"
        "<th>CDM TCA (official)</th><th>Our TCA</th><th>&Delta;t</th>"
        "<th>CDM miss (km)</th><th>Our miss (km)</th><th>Residual</th>"
        "<th>Pc</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


# --------------------------------------------------------------------------- #
# Run summary
# --------------------------------------------------------------------------- #
def latest_run_summary() -> dict | None:
    files = sorted(glob.glob(str(config.LOG_DIR / "run_summary_*.json")))
    if not files:
        return None
    try:
        data = json.loads(Path(files[-1]).read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    if isinstance(data, dict):
        data.setdefault("_file", Path(files[-1]).name)
    return data


# What each profiled stage does, in plain words, and what its rate counts.
STAGE_INFO = {
    "ingestion": ("Load the catalogue", "Read the cached catalogue and build one SGP4 model per object", ""),
    "satrec_array_build": ("Build the SGP4 array", "Pack every model into one SatrecArray", ""),
    "parallel_screen": ("Propagate and screen", "SGP4 for every object at every step, then the k-d tree search, in worker processes", "state vectors/s"),
    "propagation": ("Propagate", "SGP4 for every object at every step", "state vectors/s"),
    "spatial_search": ("Screen", "k-d tree search and closest-approach solve at each step", "steps/s"),
    "deduplication": ("Keep one row per pair", "For each pair of objects, keep the detection with the smallest miss distance and drop the rest", ""),
    "tca_refinement": ("Refine the closest", "Direct SGP4 search for the closest approach of the pairs that were closest on the first estimate", "encounters/s"),
    "alerts_csv": ("Write the alert file", "Write every encounter to conjunction_alerts.csv", ""),
    "validation": ("Validation check", "Private comparison with official messages; its results are not on this page", ""),
}
# The same stage on a --with-cdm build, where the comparison is on the page.
STAGE_VALIDATION_PRIVATE = "Comparison with official conjunction messages; its results are in the CDM section of this private page"


def _run_id(run: dict | None) -> str | None:
    if not run or not run.get("window_start_utc"):
        return None
    try:
        start = datetime.fromisoformat(str(run["window_start_utc"]))
    except ValueError:
        return None
    return start.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# --------------------------------------------------------------------------- #
# Analysis: every number the page prints is computed here
# --------------------------------------------------------------------------- #
TYPE_ORDER = ["PAYLOAD", "ROCKET BODY", "DEBRIS", "UNKNOWN"]
TYPE_NAME = {"PAYLOAD": "Payload", "ROCKET BODY": "Rocket body", "DEBRIS": "Debris", "UNKNOWN": "Unknown"}
TYPE_CLASS = {"PAYLOAD": "pay", "ROCKET BODY": "rb", "DEBRIS": "deb", "UNKNOWN": "oth"}


def _norm_type(value: object) -> str:
    text = str(value).strip().upper()
    return text if text in TYPE_NAME else "UNKNOWN"


def _is_starlink(names: pd.Series) -> np.ndarray:
    return names.astype(str).str.upper().str.startswith("STARLINK").to_numpy()


def analyse(alerts: pd.DataFrame, run: dict | None, period_min: float | None = None,
            sma: dict | None = None) -> dict:
    """Compute every figure and every condition the page's wording depends on.

    ``period_min`` is the median orbital period of the Starlink satellites in
    the cached catalogue and ``sma`` maps a NORAD ID to its orbit size
    (semi-major axis, km), when the catalogue could be read.
    """
    n = len(alerts)
    miss = alerts["miss_distance_km"].to_numpy(float)
    speed = alerts["relative_speed_km_s"].to_numpy(float)
    alt = alerts["altitude_km"].to_numpy(float)
    tca = pd.to_datetime(alerts["tca_utc"])
    ids = pd.unique(alerts[["norad_1", "norad_2"]].to_numpy().ravel())

    star_1, star_2 = _is_starlink(alerts["name_1"]), _is_starlink(alerts["name_2"])
    ss = star_1 & star_2
    oth = ~ss
    split = bool(ss.any() and oth.any())

    A: dict = {"n": n, "split": split, "n_ss": int(ss.sum()), "n_oth": int(oth.sum()),
               "n_any_star": int((star_1 | star_2).sum())}

    # -- one row per pair? The engine keeps each pair's closest detection only
    #    (logger.ConjunctionLog.deduplicate); check that this file shows it. ---- #
    id_a = alerts["norad_1"].to_numpy()
    id_b = alerts["norad_2"].to_numpy()
    pair_ids = pd.DataFrame({"a": np.minimum(id_a, id_b), "b": np.maximum(id_a, id_b)})
    A["pairs"] = int(len(pair_ids.drop_duplicates()))
    A["one_per_pair"] = A["pairs"] == n

    # -- does the newest run summary describe this alert file? -------------- #
    run_matches = bool(run) and int(run.get("distinct_encounters", -1)) == n
    A["run_matches"] = run_matches

    t0 = None
    if run_matches and run.get("window_start_utc"):
        try:
            t0 = pd.Timestamp(run["window_start_utc"]).tz_convert("UTC").tz_localize(None)
        except (ValueError, TypeError):
            t0 = None
    span_h = (tca.max() - tca.min()).total_seconds() / 3600.0
    A["window_known"] = True
    if t0 is not None and run.get("window_hours"):
        hours = float(run["window_hours"])
    else:
        # No run summary for this file: the window is not known, so use the
        # span the closest approaches really cover (never rounded up).
        t0, hours = tca.min(), max(span_h, 1.0 / 3600.0)
        A["window_known"] = False
    A["t0"], A["hours"], A["span_h"] = t0, hours, span_h
    # Axis unit for the time charts: hours, minutes for a short span, seconds
    # for a very short one, so the axis never runs past the data.
    A["tunit"] = ("h", 1.0) if hours >= 3 else (("min", 60.0) if hours * 60.0 >= 3 else ("s", 3600.0))
    A["tca_min"], A["tca_max"] = tca.min(), tca.max()

    thr = float(run["threshold_km"]) if run_matches and run.get("threshold_km") else float(config.CONJUNCTION_THRESHOLD_KM)
    if miss.max() > thr:
        thr = float(math.ceil(miss.max()))
    A["thr"] = thr

    # -- headline ------------------------------------------------------------ #
    closest = int(np.argmin(miss))
    A["lt1"] = int((miss < 1).sum())
    A["lt1_ss"] = int(((miss < 1) & ss).sum())
    A["lt100m"] = int((miss < 0.1).sum())
    A["closest_km"] = float(miss[closest])
    A["closest_pair"] = (str(alerts["name_1"].iloc[closest]), str(alerts["name_2"].iloc[closest]))
    A["objects_involved"] = int(len(ids))
    A["bands"] = [
        ("sev1", "Under 1 km", int((miss < 1).sum())),
        ("sev2", "1 to 2.5 km", int(((miss >= 1) & (miss < 2.5)).sum())),
        ("sev3", f"2.5 to {_num(thr)} km" if thr > 2.5 else "2.5 km and over", int((miss >= 2.5).sum())),
    ]

    # -- miss distance: rings of thr/20, against random crossings ------------ #
    edges = np.linspace(0.0, thr, 21)
    ring = (edges[1:] ** 2 - edges[:-1] ** 2) / thr ** 2  # share of the disc's area
    h_oth = np.histogram(miss[oth], edges)[0]
    h_ss = np.histogram(miss[ss], edges)[0]
    base = h_oth if split else np.histogram(miss, edges)[0]
    exp_base = ring * base.sum()
    ratio = np.divide(base, exp_base, out=np.ones_like(exp_base), where=exp_base > 0)
    worst = int(np.argmax(np.abs(ratio - 1)))
    exp_ss = ring * h_ss.sum()
    ratio_ss = np.divide(h_ss, exp_ss, out=np.ones_like(exp_ss), where=exp_ss > 0)
    A["miss"] = {
        "edges": edges, "w": thr / 20.0, "oth": h_oth, "ss": h_ss, "base": base,
        "exp": exp_base, "exp_ss": exp_ss,
        "dev": float(abs(ratio[worst] - 1)), "dev_bin": worst,
        "ss_first_ratio": float(h_ss[0] / exp_ss[0]) if split and exp_ss[0] > 0 else None,
        "ss_last_ratio": float(h_ss[-1] / exp_ss[-1]) if split and exp_ss[-1] > 0 else None,
        "ss_first_share": (h_ss[0], h_ss[0] + h_oth[0]),
        # A ring-by-ring comparison only means something when the smallest
        # ring would hold enough passes for chance to stay small (50 -> ~14%).
        "exp_min": float(exp_base.min()),
        "testable": bool(exp_base.min() >= 50),
        "ss_testable": bool(split and exp_ss.min() >= 50),
        # Largest gap between a Starlink × Starlink ring and its random count.
        "ss_dev": float(np.abs(ratio_ss - 1).max()) if split else 0.0,
        "ss_dev_ratio": float(ratio_ss[int(np.argmax(np.abs(ratio_ss - 1)))]) if split else 1.0,
        "ss_outer2": int(h_ss[-2:].sum()),
        "random_lt1": float(min(1.0, (1.0 / thr) ** 2)),  # share of a random disc under 1 km
        "inner": float(base[:10].sum() / exp_base[:10].sum() - 1) if exp_base[:10].sum() > 0 else 0.0,
        "outer": float(base[10:].sum() / exp_base[10:].sum() - 1) if exp_base[10:].sum() > 0 else 0.0,
    }

    # -- closing speed: 1 km/s bands ------------------------------------------ #
    s_edges = np.arange(0.0, math.ceil(speed.max()) + 1.0, 1.0)
    if len(s_edges) < 2:
        s_edges = np.array([0.0, 1.0])
    sp_all = np.histogram(speed, s_edges)[0]
    mode = int(np.argmax(sp_all))
    A["speed"] = {
        "edges": s_edges, "oth": np.histogram(speed[oth], s_edges)[0],
        "ss": np.histogram(speed[ss], s_edges)[0], "all": sp_all, "mode": mode,
        "median": float(np.median(speed)), "max": float(speed.max()),
        "ge10": int((speed >= 10).sum()),
        "median_ss": float(np.median(speed[ss])) if ss.any() else None,
        "median_oth": float(np.median(speed[oth])) if oth.any() else None,
    }

    # -- time: closest passes per hour, and close passes per block ------------- #
    h = np.clip((tca - t0).dt.total_seconds().to_numpy() / 3600.0, 0.0, hours - 1e-9)
    hb = float(max(1, int(round(hours / 72.0)))) if hours >= 12 else hours / 12.0
    nbins = max(1, int(math.ceil(hours / hb - 1e-9)))
    t_edges = hb * np.arange(nbins + 1)
    t_edges[-1] = hours
    widths = np.diff(t_edges)
    ph_oth = np.histogram(h[oth], t_edges)[0] / widths
    ph_ss = np.histogram(h[ss], t_edges)[0] / widths
    q = hours / 6.0
    first, last = h < q, h >= hours - q
    r_oth = (float((first & oth).sum() / q), float((last & oth).sum() / q))
    r_ss = (float((first & ss).sum() / q), float((last & ss).sum() / q))
    ends = ([(first & oth).sum(), (last & oth).sum(), (first & ss).sum(), (last & ss).sum()]
            if split else [first.sum(), last.sum()])
    testable = bool(min(ends) >= 100)

    # Twelve equal blocks. A block is "higher" or "lower" than the one before
    # when the change is more than twice its chance spread for counts of this
    # size (two Poisson counts: sqrt of their sum); otherwise it is "level".
    nblk = 12
    b_edges = np.linspace(0.0, hours, nblk + 1)
    blk = hours / nblk
    blk_ss = np.histogram(h[ss], b_edges)[0]

    # Is a Starlink × Starlink pile-up in a ring there from the start of the
    # window, or does it come with forecast time? (count, random count, ratio)
    def _ring(mask: np.ndarray, k: int) -> tuple[int, float, float | None]:
        expected = float(ring[k] * mask.sum())
        got = int(((miss >= edges[k]) & (miss < edges[k + 1]) & mask).sum())
        return got, expected, (got / expected if expected > 0 else None)

    A["miss"].update({
        "ss_inner_early": _ring(ss & first, 0), "ss_inner_late": _ring(ss & last, 0),
        "ss_last_early": _ring(ss & first, 19), "ss_last_late": _ring(ss & last, 19),
    })

    def _changes(counts: np.ndarray) -> list[int]:
        out = []
        for a_, b_ in zip(counts[:-1], counts[1:]):
            spread = 2.0 * math.sqrt(float(a_ + b_))
            out.append(1 if b_ - a_ > spread else (-1 if a_ - b_ > spread else 0))
        return out

    ch_ss = _changes(blk_ss)
    rise_from = len(ch_ss)  # first step from which every later step is a rise
    while rise_from > 0 and ch_ss[rise_from - 1] == 1:
        rise_from -= 1

    # The end of the window: the last orbit of a typical Starlink satellite
    # when the catalogue gave a period, otherwise a short fixed tail.
    tail_is_orbit = bool(period_min and hours * 60.0 >= 6.0 * period_min)
    tail_h = period_min / 60.0 if tail_is_orbit else min(2.0, hours / 12.0)
    before_h = 6.0 if hours >= 24 else 3.0 * tail_h
    tail = h >= hours - tail_h
    before = (h >= hours - tail_h - before_h) & ~tail
    wide = miss >= 1

    def _rates(mask: np.ndarray) -> tuple[float, float, float | None]:
        t_rate = float((mask & tail).sum() / tail_h)
        b_rate = float((mask & before).sum() / before_h)
        return t_rate, b_rate, (t_rate / b_rate if b_rate > 0 else None)

    tail_ss, tail_ss_wide, tail_ss_close, tail_oth = _rates(ss), _rates(ss & wide), _rates(ss & ~wide), _rates(oth)
    # Does the step begin inside the tail? Compare the stretch of the same
    # length just before the tail with what came before that.
    prev = (h >= hours - 2 * tail_h) & (h < hours - tail_h)
    base = (h >= hours - tail_h - before_h) & (h < hours - 2 * tail_h)
    prev_rate = float((prev & ss).sum() / tail_h)
    base_rate = float((base & ss).sum() / (before_h - tail_h)) if before_h > tail_h else 0.0
    prev_ratio = prev_rate / base_rate if base_rate > 0 else None
    tail_step = bool(testable and (tail & ss).sum() >= 100 and tail_ss[2] is not None and tail_ss[2] >= 1.25)
    # The same comparison at the start of the window: the first stretch of
    # that length against the hours after it.
    head = h < tail_h
    after = (h >= tail_h) & (h < tail_h + before_h)
    head_rate, after_rate = float((ss & head).sum() / tail_h), float((ss & after).sum() / before_h)
    head_ss = (head_rate, after_rate, head_rate / after_rate if after_rate > 0 else None)

    # -- two kinds of Starlink × Starlink pair: same height, different heights -- #
    # The catalogue gives each satellite's orbit size. Two satellites whose
    # orbit sizes agree are at the same mean height and have the same period.
    shell = None
    if sma and split:
        a1 = alerts["norad_1"].map(sma).to_numpy(float)
        a2 = alerts["norad_2"].map(sma).to_numpy(float)
        da = np.abs(a1 - a2)
        known = ss & np.isfinite(da)
        if known.sum() >= max(1000.0, 0.95 * ss.sum()):
            same, diff = known & (da < SAME_HEIGHT_KM), known & (da >= SAME_HEIGHT_KM)
            with np.errstate(invalid="ignore"):
                dp = np.abs(2.0 * math.pi * (np.sqrt(a1 ** 3 / MU_EARTH_KM3_S2) - np.sqrt(a2 ** 3 / MU_EARTH_KM3_S2)))
            outer2 = known & (miss >= edges[-3])
            same_ends = (int((same & first).sum()), int((same & last).sum()))
            diff_ends = (int((diff & first).sum()), int((diff & last).sum()))
            lt1_known, lt1_same = int((known & (miss < 1)).sum()), int((same & (miss < 1)).sum())
            tail_same, tail_diff = _rates(same), _rates(diff)
            ss_ends = (int((ss & first).sum()), int((ss & last).sum()))
            shell = {
                "n": int(known.sum()), "missing": int(ss.sum() - known.sum()),
                "n_same": int(same.sum()), "n_diff": int(diff.sum()),
                "dp_same_s": float(np.median(dp[same])) if same.any() else None,
                "da_diff_km": float(np.median(da[diff])) if diff.any() else None,
                "same_ends": same_ends, "diff_ends": diff_ends,
                "rise_share": ((same_ends[1] - same_ends[0]) / (ss_ends[1] - ss_ends[0])
                               if ss_ends[1] > ss_ends[0] else None),
                "same_ph": np.histogram(h[same], t_edges)[0] / widths,
                "diff_ph": np.histogram(h[diff], t_edges)[0] / widths,
                "same_miss": np.histogram(miss[same], edges)[0], "diff_miss": np.histogram(miss[diff], edges)[0],
                "lt1": lt1_known, "lt1_same": lt1_same, "lt1_diff": int((diff & (miss < 1)).sum()),
                "outer_n": int(outer2.sum()), "outer_diff": int((outer2 & diff).sum()),
                "outer_diff_mask": outer2 & diff,
                "tail_same": tail_same, "tail_diff": tail_diff,
                "head_same_n": int((same & head).sum()), "tail_same_n": int((same & tail).sum()),
                "head_ss_n": int((ss & head).sum()),
            }
            shell.update({
                "two_kinds": shell["n_same"] >= 100 and shell["n_diff"] >= 100,
                "inner_is_same": lt1_known >= 100 and lt1_same >= 0.8 * lt1_known,
                "outer_is_diff": shell["outer_n"] >= 100 and shell["outer_diff"] >= 0.8 * shell["outer_n"],
                "same_rising": same_ends[1] >= 100 and same_ends[1] >= 2 * max(same_ends[0], 1),
                "diff_level": diff_ends[0] > 0 and abs(diff_ends[1] / diff_ends[0] - 1) <= 0.10,
                "tail_in_same": bool(tail_same[2] is not None and tail_same[2] >= 1.25
                                     and tail_diff[2] is not None and abs(tail_diff[2] - 1) <= 0.10),
            })
    A["shell"] = shell
    A["time"] = {
        "edges": t_edges, "hb": hb, "oth": ph_oth, "ss": ph_ss, "q": q,
        "testable": testable,
        "r_oth": r_oth, "r_ss": r_ss,
        "oth_level": r_oth[0] > 0 and abs(r_oth[1] / r_oth[0] - 1) <= 0.10,
        "ss_rising": r_ss[0] > 0 and r_ss[1] / r_ss[0] >= 1.2,
        "blk": blk, "blk_ss": blk_ss, "changes": ch_ss,
        "rise_from": rise_from,
        "lead_level": all(c == 0 for c in ch_ss[:rise_from]),
        "n_rise": sum(1 for c in ch_ss if c == 1), "n_fall": sum(1 for c in ch_ss if c == -1),
        "tail_h": tail_h, "before_h": before_h, "tail_is_orbit": tail_is_orbit, "period_min": period_min,
        "tail_ss": tail_ss, "tail_ss_wide": tail_ss_wide, "tail_ss_close": tail_ss_close, "tail_oth": tail_oth,
        "tail_step": tail_step, "head_ss": head_ss,
        "prev_rate": prev_rate, "base_rate": base_rate, "prev_ratio": prev_ratio,
        # The step looks like the one-row-per-pair rule at work when the file
        # really holds one row per pair, the step is in pairs at the same
        # height (the ones that meet orbit after orbit), in the wider passes
        # and not in the closest ones, and other pairs do not move.
        "tail_fits_rule": bool(
            tail_step and A["one_per_pair"] and tail_is_orbit
            and shell is not None and shell["tail_in_same"]
            and prev_ratio is not None and prev_ratio <= 1.15
            and tail_ss_wide[2] is not None and tail_ss_wide[2] >= 1.25
            and tail_ss_close[2] is not None and tail_ss_close[2] <= tail_ss_wide[2] - 0.2
            and tail_oth[2] is not None and abs(tail_oth[2] - 1) <= 0.10
        ),
    }

    close = miss < 1
    c_oth = np.histogram(h[close & oth], b_edges)[0]
    c_ss = np.histogram(h[close & ss], b_edges)[0]
    outer = miss >= thr - 1
    o_ss = np.histogram(h[outer & ss], b_edges)[0]
    two = 2  # first and last two blocks = the same span as q
    close_ss = (int(c_ss[:two].sum()), int(c_ss[-two:].sum()))
    close_oth = (int(c_oth[:two].sum()), int(c_oth[-two:].sum()))
    outer_ss = (int(o_ss[:two].sum()), int(o_ss[-two:].sum()))
    A["close"] = {
        "edges": b_edges, "blk": hours / nblk, "oth": c_oth, "ss": c_ss,
        "span": two * hours / nblk, "ss_ends": close_ss, "oth_ends": close_oth,
        "ss_growth": close_ss[1] / close_ss[0] if close_ss[0] else None,
        "outer_growth": outer_ss[1] / outer_ss[0] if outer_ss[0] else None,
        "oth_min": int(c_oth.min()), "oth_max": int(c_oth.max()),
        "oth_steady": bool(c_oth.min() >= 30 and c_oth.max() / c_oth.min() <= 1.5),
    }

    # -- altitude: 25 km shells ----------------------------------------------- #
    lo = math.floor(alt.min() / 25.0) * 25.0
    hi = math.ceil((alt.max() + 1e-9) / 25.0) * 25.0
    a_edges = np.arange(lo, hi + 1e-9, 25.0)
    al_oth = np.histogram(alt[oth], a_edges)[0]
    al_ss = np.histogram(alt[ss], a_edges)[0]
    al_all = al_oth + al_ss
    if len(al_all) >= 2:
        pair_sum = al_all[:-1] + al_all[1:]
        k = int(np.argmax(pair_sum))
        band = (float(a_edges[k]), float(a_edges[k + 2]))
    else:
        k, band = 0, (float(a_edges[0]), float(a_edges[-1]))
    in_band = (alt >= band[0]) & (alt < band[1])
    outside = al_all.copy()
    outside[k:k + 2] = 0
    k2 = int(np.argmax(outside))
    A["alt"] = {
        "edges": a_edges, "oth": al_oth, "ss": al_ss, "band": band,
        "in_band": int(in_band.sum()), "in_band_ss": int((in_band & ss).sum()),
        "in_band_oth": int((in_band & oth).sum()),
        "in_band_one_star": int((in_band & oth & (star_1 | star_2)).sum()),
        "next": (float(a_edges[k2]), float(a_edges[k2 + 1]), int(outside[k2])),
        "min": float(alt.min()), "max": float(alt.max()),
    }

    # -- latitude: 5 degree bands (TEME z is the Earth's rotation axis) --------- #
    A["lat"] = None
    if {"x_km", "y_km", "z_km"} <= set(alerts.columns):
        xyz = alerts[["x_km", "y_km", "z_km"]].to_numpy(float)
        radius = np.linalg.norm(xyz, axis=1)
        ok = radius > 0
        lat = np.degrees(np.arcsin(np.clip(xyz[ok, 2] / radius[ok], -1.0, 1.0)))
        l_edges = np.arange(-90.0, 90.0001, 5.0)
        ab_edges = np.arange(0.0, 90.0001, 5.0)
        ss_ok, oth_ok = ss[ok], oth[ok]
        ab_ss = np.histogram(np.abs(lat[ss_ok]), ab_edges)[0]
        ab_oth = np.histogram(np.abs(lat[oth_ok]), ab_edges)[0]
        ab_all = ab_ss + ab_oth
        ks = int(np.argmax(ab_ss)) if ss_ok.any() else 0
        ko = int(np.argmax(ab_oth if split else ab_all))
        A["lat"] = {
            "edges": l_edges, "oth": np.histogram(lat[oth_ok], l_edges)[0],
            "ss": np.histogram(lat[ss_ok], l_edges)[0],
            "ss_peak": (float(ab_edges[ks]), float(ab_edges[ks + 1]), int(ab_ss[ks])),
            "ss_beyond": int(ab_ss[ks + 1:].sum()), "ss_n": int(ss_ok.sum()),
            "oth_peak": (float(ab_edges[ko]), float(ab_edges[ko + 1]), int((ab_oth if split else ab_all)[ko])),
            "oth_n": int(oth_ok.sum()) if split else int(ok.sum()),
            "oth_ge70": int((np.abs(lat[oth_ok if split else np.ones_like(ok[ok])]) >= 70).sum()),
            "ss_ge70": int((np.abs(lat[ss_ok]) >= 70).sum()),
        }

    # -- object types ---------------------------------------------------------- #
    A["types"] = None
    A["debris"] = None
    if {"type_1", "type_2"} <= set(alerts.columns):
        t1 = alerts["type_1"].map(_norm_type).to_numpy()
        t2 = alerts["type_2"].map(_norm_type).to_numpy()
        rank = {t: i for i, t in enumerate(TYPE_ORDER)}
        r1 = np.vectorize(rank.get)(t1)
        r2 = np.vectorize(rank.get)(t2)
        a_, b_ = np.minimum(r1, r2), np.maximum(r1, r2)
        key = a_ * len(TYPE_ORDER) + b_
        rows = []
        for code in np.unique(key):
            m = key == code
            ta, tb = TYPE_ORDER[int(code) // len(TYPE_ORDER)], TYPE_ORDER[int(code) % len(TYPE_ORDER)]
            label = f"{TYPE_NAME[ta]} × {TYPE_NAME[tb].lower()}"
            rows.append({
                "label": label, "types": (ta, tb), "total": int(m.sum()),
                "oth": int((m & oth).sum()), "ss": int((m & ss).sum()),
                "lt1": int((m & close).sum()),
            })
        rows.sort(key=lambda r: -r["total"])
        deb = (t1 == "DEBRIS") | (t2 == "DEBRIS")
        A["types"] = {
            "rows": rows,
            "any_debris": int(deb.sum()),
            "debris_debris": int(((t1 == "DEBRIS") & (t2 == "DEBRIS")).sum()),
        }

        # Debris families: most debris is catalogued as "<PARENT> DEB". Some
        # names carry more after DEB ("FENGYUN 1C DEB *", "FREGAT DEB (TANK)");
        # those are counted with the parent. Debris with any other name
        # ("COSMOS 1867 COOLANT") belongs to no family here.
        n1 = alerts["name_1"].astype(str).str.strip()
        n2 = alerts["name_2"].astype(str).str.strip()
        family = r"^(.+?\sDEB)(?=\s|$)"
        f1 = n1.str.upper().str.extract(family)[0]
        f2 = n2.str.upper().str.extract(family)[0]
        is_d1, is_d2 = t1 == "DEBRIS", t2 == "DEBRIS"
        d1 = f1.notna().to_numpy() & is_d1
        d2 = f2.notna().to_numpy() & is_d2
        if (d1 | d2).any():
            fam = pd.concat([f1[d1], f2[d2]]).value_counts()
            fams = []
            f1a, f2a = f1.to_numpy(), f2.to_numpy()
            for name in fam.index[:12]:
                m1 = (f1a == name) & d1
                m2 = (f2a == name) & d2
                fams.append({
                    "name": name, "total": int((m1 | m2).sum()),
                    "same": int((m1 & m2).sum()),
                    "fragments": int(len(np.unique(np.concatenate([id_a[m1], id_b[m2]])))),
                    "lt1": int(((m1 | m2) & close).sum()),
                })
            fams.sort(key=lambda r: -r["total"])
            lead = [r["name"] for r in fams[:3]]
            in_lead = (np.isin(f1a, lead) & d1) | (np.isin(f2a, lead) & d2)
            # every debris object in the file, once, with its name and family
            objs = pd.concat([
                pd.DataFrame({"id": id_a[is_d1], "name": n1.to_numpy()[is_d1], "fam": f1a[is_d1]}),
                pd.DataFrame({"id": id_b[is_d2], "name": n2.to_numpy()[is_d2], "fam": f2a[is_d2]}),
            ])
            appearances = objs.copy()
            objs = objs.drop_duplicates("id")
            suffixed = appearances[appearances["fam"].notna() & (appearances["name"].str.upper() != appearances["fam"])]
            unnamed = appearances[appearances["fam"].isna()]
            A["debris"] = {
                "rows": fams[:8], "any_debris": int(deb.sum()),
                "named": int((d1 | d2).sum()),
                "families": int(fam.index.nunique()),
                "lead": lead, "lead_union": int(in_lead.sum()),
                "objects": int(len(objs)), "objects_named": int(objs["fam"].notna().sum()),
                "suffix_example": str(suffixed["name"].value_counts().index[0]) if len(suffixed) else None,
                "other_example": str(unnamed["name"].value_counts().index[0]) if len(unnamed) else None,
            }

    # -- refinement: which rows the engine searched again ------------------------ #
    A["refined"] = None
    if "refined" in alerts.columns:
        ref = alerts["refined"].astype(bool).to_numpy()
        k = int(ref.sum())
        A["refined"] = k
        if k:
            smallest = np.argsort(miss, kind="stable")[:k]
            widest = float(miss[ref].max())
            A["refined_in_top"] = int(ref[smallest].sum())
            A["refined_widest_km"] = widest
            A["refined_widest_rank"] = int((miss < widest).sum()) + 1
            A["unrefined_closest_km"] = float(miss[~ref].min()) if (~ref).any() else None
    A["ss_mask"], A["hours_into"] = ss, h
    return A


# --------------------------------------------------------------------------- #
# SVG chart builders (no chart library: plain strings)
# --------------------------------------------------------------------------- #
def _ticks(vmax: float, target: int = 4) -> tuple[list[float], float]:
    """Clean axis ticks from 0 to a rounded top that covers ``vmax``."""
    if vmax <= 0:
        return [0.0, 1.0], 1.0
    raw = vmax / target
    mag = 10 ** math.floor(math.log10(raw))
    step = mag
    for m in (1, 2, 2.5, 5, 10):
        step = m * mag
        if vmax / step <= target + 0.5:
            break
    if vmax >= 5 and step < 1:
        step = 1.0
    top = math.ceil(vmax / step - 1e-9) * step
    count = int(round(top / step))
    return [i * step for i in range(count + 1)], top


def _tick_label(value: float) -> str:
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.2f}".rstrip("0")


def _vbar(x: float, y: float, w: float, h: float, cls: str, rounded: bool = True) -> str:
    """A column: rounded at the data end, square on the baseline."""
    if h <= 0 or w <= 0:
        return ""
    r = min(4.0, w / 2.0, h) if rounded else 0.0
    y0 = y + h
    if r < 0.6:
        return f'<rect class="{cls}" x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}"/>'
    return (
        f'<path class="{cls}" d="M{x:.1f},{y0:.1f}V{y + r:.1f}Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f}'
        f'H{x + w - r:.1f}Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}V{y0:.1f}Z"/>'
    )


def _hbar(x: float, y: float, w: float, h: float, cls: str, rounded: bool = True) -> str:
    """A horizontal bar: rounded at the data end, square on the baseline."""
    if w <= 0 or h <= 0:
        return ""
    r = min(4.0, h / 2.0, w) if rounded else 0.0
    if r < 0.6:
        return f'<rect class="{cls}" x="{x:.1f}" y="{y:.1f}" width="{w:.1f}" height="{h:.1f}"/>'
    return (
        f'<path class="{cls}" d="M{x:.1f},{y:.1f}H{x + w - r:.1f}Q{x + w:.1f},{y:.1f} {x + w:.1f},{y + r:.1f}'
        f'V{y + h - r:.1f}Q{x + w:.1f},{y + h:.1f} {x + w - r:.1f},{y + h:.1f}H{x:.1f}Z"/>'
    )


def _frame(W: int, H: int, L: int, R: int, T: int, B: int, top: float, ticks: list[float],
           x_ticks: list[tuple[float, str]], x_title: str, y_title: str) -> list[str]:
    """Gridlines, axes, tick labels and axis titles shared by the x/y charts."""
    PW, PH = W - L - R, H - T - B
    out = [f'<text class="axt" x="{L - 44}" y="{T - 12}">{_e(y_title)}</text>']
    for v in ticks:
        y = T + PH - v / top * PH
        if v:
            out.append(f'<line class="grid" x1="{L}" x2="{W - R}" y1="{y:.1f}" y2="{y:.1f}"/>')
        out.append(f'<text class="ax" x="{L - 8}" y="{y + 3.8:.1f}" text-anchor="end">{_tick_label(v)}</text>')
    out.append(f'<line class="axis" x1="{L}" x2="{W - R}" y1="{T + PH}" y2="{T + PH}"/>')
    for x, label in x_ticks:
        out.append(f'<line class="axis" x1="{x:.1f}" x2="{x:.1f}" y1="{T + PH}" y2="{T + PH + 4}"/>')
        out.append(f'<text class="ax" x="{x:.1f}" y="{T + PH + 17}" text-anchor="middle">{_e(label)}</text>')
    out.append(f'<text class="axt" x="{L + PW / 2:.1f}" y="{H - 6}" text-anchor="middle">{_e(x_title)}</text>')
    return out


def columns_chart(edges, series, *, mode: str, x_ticks, x_title: str, y_title: str,
                  tips: list[str], aria: str, ref: dict | None = None,
                  annot: list[tuple[int, int, str, str]] | None = None,
                  gap: tuple[int, int, str] | None = None,
                  W: int = 720, H: int = 322) -> str:
    """Histogram columns. ``series`` = [(class, values)], grouped or stacked.

    ``gap`` = (first bin, last bin + 1, label) marks bins that are left out of
    this panel on purpose, so an empty stretch is never read as "no data".
    """
    L, R, T, B = 60, 14, 30, 46
    PW, PH = W - L - R, H - T - B
    nb = len(edges) - 1
    vals = [np.asarray(v, float) for _, v in series]
    vmax = float(np.sum(vals, axis=0).max()) if mode == "stacked" else float(max(v.max() for v in vals))
    if ref is not None:
        vmax = max(vmax, float(np.max(ref["values"])))
    ticks, top = _ticks(vmax)
    X = lambda e: L + (e - edges[0]) / (edges[-1] - edges[0]) * PW  # noqa: E731
    Y = lambda v: T + PH - v / top * PH  # noqa: E731
    base = T + PH

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{_e(aria)}">']
    out += _frame(W, H, L, R, T, B, top, ticks, [(X(v), lab) for v, lab in x_ticks], x_title, y_title)
    if gap is not None:
        g0, g1 = X(edges[gap[0]]), X(edges[gap[1]])
        out.append(f'<rect class="gapband" x="{g0:.1f}" y="{T}" width="{g1 - g0:.1f}" height="{PH}"/>')
        out.append(f'<text class="gaplbl" x="{g1 + 7:.1f}" y="{T + 11}">{_e(gap[2])}</text>')
    centres: list[list[float]] = [[] for _ in series]
    tops: list[list[float]] = [[] for _ in series]
    for i in range(nb):
        x0, x1 = X(edges[i]), X(edges[i + 1])
        bw = x1 - x0
        pad = max(0.75, min(5.0, bw * 0.14))
        if mode == "grouped":
            k = len(series)
            w = min(24.0, (bw - 2 * pad - 2.0 * (k - 1)) / k)
            start = x0 + (bw - (k * w + 2.0 * (k - 1))) / 2
            for j, (cls, _) in enumerate(series):
                v = vals[j][i]
                x = start + j * (w + 2.0)
                out.append(_vbar(x, Y(v), w, base - Y(v), f"s-{cls}"))
                centres[j].append(x + w / 2)
                tops[j].append(Y(v))
        else:
            w = min(24.0, bw - 2 * pad)
            x = x0 + (bw - w) / 2
            seg_gap = 2.0 if w >= 8 else 1.0
            acc = 0.0
            present = [j for j in range(len(series)) if vals[j][i] > 0]
            for j, (cls, _) in enumerate(series):
                v = vals[j][i]
                y_top, y_bot = Y(acc + v), Y(acc)
                if v > 0:
                    is_last = j == present[-1]
                    hgt = y_bot - y_top - (0 if j == present[0] else seg_gap)
                    out.append(_vbar(x, y_top, w, max(hgt, 0.8), f"s-{cls}", rounded=is_last))
                acc += v
                centres[j].append(x + w / 2)
                tops[j].append(y_top)
    if ref is not None:
        j = ref.get("series", 0)
        pts = " ".join(f"{centres[j][i]:.1f},{Y(float(ref['values'][i])):.1f}" for i in range(nb))
        out.append(f'<polyline class="ref" points="{pts}"/>')
    for i, j, text, where in annot or []:
        if where == "right":
            out.append(f'<text class="val" x="{centres[j][i] + 10:.1f}" y="{tops[j][i] + 10:.1f}">{_e(text)}</text>')
        else:
            out.append(f'<text class="val" x="{centres[j][i]:.1f}" y="{tops[j][i] - 6:.1f}" text-anchor="middle">{_e(text)}</text>')
    for i in range(nb):
        x0, x1 = X(edges[i]), X(edges[i + 1])
        out.append(f'<rect class="hit" x="{x0:.1f}" y="{T}" width="{x1 - x0:.1f}" height="{PH}" data-tip="{tips[i]}"/>')
    out.append("</svg>")
    return "".join(out)


def line_chart(edges, series, *, x_ticks, x_title: str, y_title: str, tips: list[str],
               aria: str, W: int = 720, H: int = 322) -> str:
    """Lines through bin centres. ``series`` = [(class, end label, values)].

    A class may carry a second word, as in ``"ss part"``: the line is then
    drawn dashed and its end mark is a ring, for a part of another series.
    """
    L, R, T, B = 60, 138, 30, 46
    PW, PH = W - L - R, H - T - B
    nb = len(edges) - 1
    vmax = max(float(np.max(v)) for _, _, v in series)
    ticks, top = _ticks(vmax)
    X = lambda e: L + (e - edges[0]) / (edges[-1] - edges[0]) * PW  # noqa: E731
    Y = lambda v: T + PH - v / top * PH  # noqa: E731
    mids = [(edges[i] + edges[i + 1]) / 2 for i in range(nb)]

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{_e(aria)}">']
    out += _frame(W, H, L, R, T, B, top, ticks, [(X(v), lab) for v, lab in x_ticks], x_title, y_title)
    ends = []
    for cls, label, values in series:
        d = "M" + "L".join(f"{X(m):.1f},{Y(float(v)):.1f}" for m, v in zip(mids, values))
        base, _, part = cls.partition(" ")
        out.append(f'<path class="line l-{base}{" part" if part else ""}" d="{d}"/>')
        ends.append([X(mids[-1]), Y(float(values[-1])), cls, label])
    ends.sort(key=lambda e: e[1])
    label_y = [e[1] for e in ends]
    for i in range(1, len(label_y)):  # keep end labels at least 16 px apart
        if label_y[i] - label_y[i - 1] < 16:
            label_y[i] = label_y[i - 1] + 16
    for (x, y, cls, label), ly in zip(ends, label_y):
        base, _, part = cls.partition(" ")
        if part:
            out.append(f'<circle class="ring l-{base}" cx="{x:.1f}" cy="{y:.1f}" r="3.6"/>')
        else:
            out.append(f'<circle class="dot s-{base}" cx="{x:.1f}" cy="{y:.1f}" r="4.5"/>')
        out.append(f'<text class="lbl" x="{x + 10:.1f}" y="{ly + 4:.1f}">{_e(label)}</text>')
    for i in range(nb):
        x0, x1 = X(edges[i]), X(edges[i + 1])
        out.append(f'<rect class="hit" x="{x0:.1f}" y="{T}" width="{x1 - x0:.1f}" height="{PH}" data-tip="{tips[i]}"/>')
    out.append("</svg>")
    return "".join(out)


def hbar_chart(rows, *, x_title: str, aria: str, label_w: int = 176, W: int = 720) -> str:
    """Ranked horizontal bars. ``rows`` = [{label, segs: [(class, value)], tip}]."""
    row_h, thick = 28, 14
    L, R, T, B = label_w, 74, 8, 44
    PW = W - L - R
    H = T + row_h * len(rows) + B
    vmax = max(sum(v for _, v in r["segs"]) for r in rows)
    ticks, top = _ticks(vmax)
    X = lambda v: L + v / top * PW  # noqa: E731
    base = T + row_h * len(rows)

    out = [f'<svg viewBox="0 0 {W} {H}" role="img" aria-label="{_e(aria)}">']
    for v in ticks:
        if v:
            out.append(f'<line class="grid" x1="{X(v):.1f}" x2="{X(v):.1f}" y1="{T}" y2="{base}"/>')
        anchor = "start" if v == 0 else "middle"
        out.append(f'<text class="ax" x="{X(v):.1f}" y="{base + 16}" text-anchor="{anchor}">{_tick_label(v)}</text>')
    out.append(f'<line class="axis" x1="{L}" x2="{L}" y1="{T}" y2="{base}"/>')
    out.append(f'<text class="axt" x="{L + PW / 2:.1f}" y="{H - 6}" text-anchor="middle">{_e(x_title)}</text>')
    for i, r in enumerate(rows):
        y = T + i * row_h + (row_h - thick) / 2
        out.append(f'<text class="lbl" x="{L - 10}" y="{y + thick - 3:.1f}" text-anchor="end">{_e(r["label"])}</text>')
        x = float(L)
        present = [k for k, (_, v) in enumerate(r["segs"]) if v > 0]
        for k, (cls, v) in enumerate(r["segs"]):
            if v <= 0:
                continue
            w = max(v / top * PW, 1.5)
            gap = 0.0 if k == present[0] else 2.0
            out.append(_hbar(x + gap, y, max(w - gap, 1.0), thick, f"s-{cls}", rounded=k == present[-1]))
            x += w
        total = sum(v for _, v in r["segs"])
        out.append(f'<text class="val" x="{x + 7:.1f}" y="{y + thick - 3:.1f}">{_i(total)}</text>')
        out.append(f'<rect class="hit" x="0" y="{T + i * row_h}" width="{W}" height="{row_h}" data-tip="{r["tip"]}"/>')
    out.append("</svg>")
    return "".join(out)


def _type_glyph(kind: str) -> str:
    """Shape + colour per object type, so colour is never the only cue."""
    cls = TYPE_CLASS.get(kind, "oth")
    shape = {
        "pay": '<circle cx="6" cy="6" r="5"/>',
        "rb": '<path d="M6 0.6 11.6 11H0.4Z"/>',
        "deb": '<path d="M1.2 3 3 1.2 6 4.2 9 1.2 10.8 3 7.8 6 10.8 9 9 10.8 6 7.8 3 10.8 1.2 9 4.2 6Z"/>',
        "oth": '<path d="M6 0.4 11.6 6 6 11.6 0.4 6Z"/>',
    }[cls]
    return f'<svg class="ty {cls}" viewBox="0 0 12 12" aria-hidden="true">{shape}</svg>'


# --------------------------------------------------------------------------- #
# Page pieces
# --------------------------------------------------------------------------- #
def tile(key: str, value: str, sub: str = "", tone: str = "", lead: bool = False) -> str:
    cls = f" {tone}" if tone else ""
    sub_html = f"<div class='s'>{sub}</div>" if sub else ""
    return (
        f"<div class='tile{' lead' if lead else ''}'><div class='k'>{key}</div>"
        f"<div class='v{cls}'>{value}</div>{sub_html}</div>"
    )


def _table(head: list[str], rows: list[list[str]], left: int = 1) -> str:
    th = "".join(f"<th{' class=l' if i < left else ''}>{h}</th>" for i, h in enumerate(head))
    body = "".join(
        "<tr>" + "".join(f"<td{' class=l' if i < left else ''}>{c}</td>" for i, c in enumerate(r)) + "</tr>"
        for r in rows
    )
    return f"<div class='scroll'><table><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>"


def _numbers(table_html: str) -> str:
    return f"<details><summary>Show the numbers behind this figure</summary>{table_html}</details>"


def _legend(items: list[tuple[str, str]]) -> str:
    return "<div class='legend'>" + "".join(
        f"<span><i class='sw {cls}'></i>{_e(label)}</span>" for cls, label in items
    ) + "</div>"


def _figure(no: int, fid: str, title: str, shows: str, legend: str, plot: str,
            take: list[str], numbers: str) -> str:
    paras = "".join(take)
    return (
        f"<figure class='fig' id='{fid}'>"
        f"<div class='fhead'><span class='fno'>Figure {no}</span><h3>{title}</h3></div>"
        f"<p class='shows'>{shows}</p>"
        f"<div class='plot'>{legend}{plot}</div>"
        f"<div class='read'><div class='eyebrow'>What to take from it</div>{paras}</div>"
        f"{numbers}</figure>"
    )


SERIES_NAME = {"oth": "Other pairs", "ss": "Starlink × Starlink", "all": "All pairs"}
# The dashed line in the hourly figure: one wording for its end label and its tooltip row.
PART_NAME = "of which same height"


def _series(A: dict, block: dict) -> list[tuple[str, np.ndarray]]:
    """The page's one split: Starlink × Starlink against everything else."""
    if A["split"]:
        return [("oth", block["oth"]), ("ss", block["ss"])]
    return [("oth", np.asarray(block["oth"]) + np.asarray(block["ss"]))]


def _series_legend(A: dict, extra: list[tuple[str, str]] | None = None, line: bool = False) -> str:
    kind = "line " if line else ""
    items = ([(kind + "oth", SERIES_NAME["oth"]), (kind + "ss", SERIES_NAME["ss"])]
             if A["split"] else [])
    return _legend(items + (extra or [])) if items or extra else ""


def _rng(lo: float, hi: float, unit: str) -> str:
    return f"{_num(lo)}–{_num(hi)} {unit}"


# ---- figures ----------------------------------------------------------------- #
def _piles(A: dict) -> tuple[bool, bool]:
    """Which Starlink × Starlink pile-ups the miss-distance figure reports:
    (under the first ring, in the last ring). Both False when there are too
    few rows to compare rings with random crossings."""
    M = A["miss"]
    if not (A["split"] and M["ss_first_ratio"] is not None and M["ss_testable"]):
        return False, False
    return M["ss_first_ratio"] >= 1.5, bool(M["ss_last_ratio"] and M["ss_last_ratio"] >= 1.5)


def _kinds_explained(A: dict) -> bool:
    """True when the miss-distance figure explains same-height and different-height pairs."""
    S = A["shell"]
    return bool(any(_piles(A)) and S and S["two_kinds"])


def _pile_ups(A: dict, inner: bool, outer: bool) -> str:
    """Full-width box under the miss-distance figure: where the Starlink ×
    Starlink surplus sits, and what the file and the catalogue say about it."""
    M, S, T = A["miss"], A["shell"], A["time"]
    e, w = M["edges"], M["w"]
    one = A["one_per_pair"]
    q = _hspan(T["q"])
    close_ref = f"<a href='#fig-close'>Figure {A['fig_no']['close']}</a>"
    close_ref_lc = f"<a href='#fig-close'>figure {A['fig_no']['close']}</a>"
    random_lt1 = _pct(M["random_lt1"], 1.0)
    ie, il = M["ss_inner_early"], M["ss_inner_late"]
    le, ll = M["ss_last_early"], M["ss_last_late"]
    # Is the close pile-up missing at the start of the window and there at the end?
    inner_timed = ie[2] is not None and il[2] is not None and min(ie[1], il[1]) >= 10
    inner_late_only = bool(inner_timed and ie[2] <= 1.2 and il[2] >= 1.5)
    inner_split = (f"under {_num(w)} km Starlink × Starlink has {_times(ie[2])} its random count in the first {q} "
                   f"({_i(ie[0])} {_plural(ie[0], 'row')}) and {_times(il[2])} in the last {q}") if inner_timed else ""
    kinds = bool(S and S["two_kinds"])

    intro = ""
    if kinds:
        intro = (
            "<p>The cached catalogue gives the size of each satellite's orbit (its semi-major axis), which sets its mean height and its period. "
            f"In <b class='num'>{_i(S['n_same'])}</b> of the {_i(S['n'])} Starlink × Starlink rows the two orbits are within "
            f"{_num(SAME_HEIGHT_KM)} km of each other in size: two satellites at the same height"
            + (f", with periods a median {S['dp_same_s']:.2f} s apart" if S["dp_same_s"] is not None else "")
            + f". In the other <b class='num'>{_i(S['n_diff'])}</b> the heights differ"
            + (f", by a median {S['da_diff_km']:.1f} km" if S["da_diff_km"] is not None else "") + "."
            + (f" {_i(S['missing'])} more {_plural(S['missing'], 'row has', 'rows have')} a satellite that is not in the cached catalogue "
               f"and {_plural(S['missing'], 'is', 'are')} left out." if S["missing"] else "")
            + "</p>"
        )

    cols = []
    if inner:
        if kinds and S["inner_is_same"]:
            head = "Under 1 km: same-height pairs."
            text = (f"{_i(S['lt1_same'])} of the {_i(S['lt1'])} Starlink × Starlink rows under 1 km "
                    f"(<span class='num'>{_pct(S['lt1_same'], S['lt1'])}</span>) are same-height pairs.")
            if S["same_rising"]:
                text += (f" Such pairs are scarce at the start of the forecast and common at its end "
                         f"({_i(S['same_ends'][0])} {_plural(S['same_ends'][0], 'row')} in the first {q}, {_i(S['same_ends'][1])} in the last {q})")
                text += f", and the pile-up follows them: {inner_split}." if inner_late_only else "."
                text += f" {close_ref} follows that growth and gives a likely cause for it."
            elif inner_split:
                text += f" Through the forecast, {inner_split}."
            paras = [text]
            same_lt1 = S["lt1_same"] / S["n_same"] if S["n_same"] else 0.0
            if one and S["dp_same_s"] is not None and S["dp_same_s"] <= 1.0 and same_lt1 >= 3 * M["random_lt1"]:
                paras.append(
                    "<span class='likely'>A likely cause of how close they come:</span> with no height gap between them and the same period, "
                    "the two satellites meet at the same crossing orbit after orbit, a little closer or wider each time, and the file keeps "
                    f"the closest of those passes. {_pct(S['lt1_same'], S['n_same'])} of same-height rows are under 1 km, against "
                    f"{random_lt1} for a random crossing."
                )
        else:
            head = f"Under {_num(w)} km."
            if inner_late_only:
                text = (f"This pile-up is not there at the start of the forecast: {inner_split}. So it belongs with the growth through the "
                        f"forecast that {close_ref_lc} follows and gives a likely cause for.")
            elif inner_split:
                text = f"Through the forecast, {inner_split}. This page does not test why these pairs come so close."
            else:
                text = "This page does not test why these pairs come so close."
            if one and inner_late_only:
                text += " Keeping only each pair's closest pass adds to it, by an amount this page cannot size."
            paras = [text]
        cols.append((head, paras))
    if outer:
        rng = _rng(e[-3], e[-1], "km")
        if kinds and S["outer_is_diff"]:
            head = f"{_num(e[-3])} to {_num(e[-1])} km: different-height pairs."
            d0, d1 = S["diff_ends"]
            text = (f"{_i(S['outer_diff'])} of the {_i(S['outer_n'])} Starlink × Starlink rows in the two outermost rings "
                    f"(<span class='num'>{_pct(S['outer_diff'], S['outer_n'])}</span>) are different-height pairs. ")
            text += (f"This pile-up is there from the first hours and changes little: different-height pairs make {_i(d0)} rows in the first {q} "
                     f"and {_i(d1)} in the last {q}." if S["diff_level"] else
                     f"Different-height pairs make {_i(d0)} {_plural(d0, 'row')} in the first {q} and {_i(d1)} in the last {q}.")
            if S["n_diff"] and S["lt1_diff"] == 0:
                text += f" None of them passes under 1 km, against {random_lt1} for a random crossing."
            elif S["n_diff"] and S["lt1_diff"] / S["n_diff"] <= 0.5 * M["random_lt1"]:
                text += f" Only {_pct(S['lt1_diff'], S['n_diff'])} of them pass under 1 km, against {random_lt1} for a random crossing."
            paras = [text]
            G = A.get("gap_sample")
            if G and G["share"] >= 0.8:
                paras.append(
                    "<span class='likely'>A likely cause:</span> shells at different heights. Two satellites in such shells cannot pass closer "
                    "than the height gap where their paths cross. Recomputed with SGP4 for this page, "
                    f"{_i(G['used'])} of these rows (taken evenly through the file) have a median height difference of "
                    f"<span class='num'>{G['gap_km']:.1f} km</span> at closest approach, {G['share'] * 100:.1f}% of the miss distance: "
                    "these passes miss by height. This page does not test why the gap is that size."
                )
            else:
                paras.append("This page does not test why these pairs sit at the far end.")
        else:
            head = f"{_num(e[-3])} to {_num(e[-1])} km."
            text = f"{_pct(M['ss_outer2'], A['n_ss'])} of Starlink × Starlink rows are in the two outermost rings ({rng})."
            if le[2] is not None and ll[2] is not None and min(le[1], ll[1]) >= 10:
                rates = f"({_i(le[0] / T['q'])} and {_i(ll[0] / T['q'])} rows an hour in the last ring)"
                text += (f" This pile-up is there from the first hours: the last ring holds {_times(le[2])} its random count in the first {q} "
                         f"and {_times(ll[2])} in the last {q} {rates}." if le[2] >= 1.5 else
                         f" The last ring holds {_times(le[2])} its random count in the first {q} and {_times(ll[2])} in the last {q} {rates}.")
            text += " This page does not test why."
            paras = [text]
        cols.append((head, paras))

    blocks = ["<div>" + "".join(
        f"<p>{'<b>' + head + '</b> ' if k == 0 else ''}{para}</p>" for k, para in enumerate(paras)
    ) + "</div>" for head, paras in cols]
    body = f"<div class='two'>{''.join(blocks)}</div>" if len(blocks) == 2 else "".join(blocks)
    title = "The two Starlink × Starlink pile-ups" if len(cols) == 2 else "The Starlink × Starlink pile-up"
    # The take-away first, for a reader who skims. It only restates shares the
    # paragraphs below give, and only for a pile-up the catalogue split explains.
    facts = []
    if inner and kinds and S["inner_is_same"]:
        facts.append(f"{_pct(S['lt1_same'], S['lt1'])} of the Starlink × Starlink rows under 1 km are pairs at the same height")
    if outer and kinds and S["outer_is_diff"]:
        rows_at = "those" if facts else "the Starlink × Starlink rows"
        facts.append(f"{_pct(S['outer_diff'], S['outer_n'])} of {rows_at} at {_num(e[-3])} to {_num(e[-1])} km are pairs at different heights")
    gist = ""
    if len(facts) == 2:
        gist = f"<p class='gist'>In short, each pile-up is a different kind of pair: {facts[0]}, and {facts[1]}.</p>"
    elif facts:
        gist = f"<p class='gist'>In short: {facts[0]}.</p>"
    return f"<div class='also wide'><div class='eyebrow'>{title}</div>{gist}{intro}{body}</div>"


def fig_miss(A: dict, no: int) -> str:
    one = A["one_per_pair"] and A["n"] > 1
    M, S = A["miss"], A["shell"]
    e, w, thr = M["edges"], M["w"], A["thr"]
    split = A["split"]
    who = "Pairs other than Starlink × Starlink" if split else "The encounters"
    ref_name = "Other pairs if crossings were random" if split else "Random crossings"
    tips = []
    for i in range(20):
        rows = [("oth", _i(M["base"][i]), SERIES_NAME["oth"] if split else "encounters"),
                ("ref", _i(M["exp"][i]), "if crossings were random")]
        if split:
            rows.append(("ss", _i(M["ss"][i]), SERIES_NAME["ss"]))
        tips.append(_tip(f"Miss distance {_rng(e[i], e[i + 1], 'km')}", rows))
    step = 1 if thr <= 10 else max(1, int(round(thr / 5)))
    plot = columns_chart(
        e, _series(A, M), mode="grouped",
        x_ticks=[(v, _num(v)) for v in np.arange(0, thr + 1e-9, step)],
        x_title="Miss distance at closest approach (km)",
        y_title=f"Encounters per {_num(w)} km ring", tips=tips,
        ref={"values": M["exp"], "series": 0},
        annot=[(19, 1, _i(M["ss"][19]), "above")] if split and M["ss"][19] >= M["base"].max() else None,
        aria=f"Histogram of miss distance in {_num(w)} km rings, with the random-crossing reference line",
    )
    take = []
    lean = ""       # one-row-per-pair remark on the other pairs' small surplus
    piles = ""      # full-width box on the Starlink × Starlink pile-ups
    worst = _rng(e[M["dev_bin"]], e[M["dev_bin"] + 1], "km")
    if not M["testable"]:
        take.append(
            f"<p>With {_i(M['base'].sum())} {_plural(M['base'].sum(), 'encounter')} the innermost ring would hold {f"only {M['exp_min']:.0f}" if M['exp_min'] >= 1 else 'less than one'} if crossings were random. "
            "That is too few to compare the shape with the line ring by ring.</p>"
        )
    elif M["dev"] <= 0.20:
        half = _num(thr / 2)
        text = (
            f"<p>{who} stay close to the random-crossing line: every ring is within "
            f"<b class='num'>{M['dev'] * 100:.1f}%</b> of it (the largest gap is in the {worst} ring). "
            "That is a check on the screening: a search that lost many wide passes or invented close ones would bend far from the line."
        )
        if M["inner"] > 0.02 and M["outer"] < 0:
            text += (f" The fit is close, not exact: the rings under {half} km hold {M['inner'] * 100:.1f}% more encounters than the line "
                     f"and the rings beyond it {abs(M['outer']) * 100:.1f}% fewer."
                     + ("" if one else " This page does not test why."))
            lean = (f" The surplus of {'other pairs' if split else 'encounters'} under {half} km ({M['inner'] * 100:.1f}%) "
                    "is in that direction.")
        elif M["inner"] < -0.02 and M["outer"] > 0:
            text += (f" The fit is close, not exact: the rings under {half} km hold {abs(M['inner']) * 100:.1f}% fewer encounters than the line "
                     f"and the rings beyond it {M['outer'] * 100:.1f}% more. This page does not test why.")
        take.append(text + "</p>")
    else:
        take.append(
            f"<p>{who} depart from the random-crossing line by up to "
            f"<b class='num'>{M['dev'] * 100:.1f}%</b> (in the {worst} ring), so they are not spread as random crossings would be.</p>"
        )
    if split and M["ss_first_ratio"] is not None and M["ss_testable"]:
        a, b = M["ss_first_share"]
        inner_pile, outer_pile = _piles(A)
        text = f"<p>Starlink × Starlink pairs are {_pct(A['n_ss'], A['n'])} of all encounters"
        if b:  # only when some encounter is in the innermost ring at all
            text += f" {'but' if inner_pile else 'and'} {_pct(a, b)} of those under {_num(w)} km"
        if inner_pile:
            text += f": <b class='num'>{_times(M['ss_first_ratio'])}</b> what random crossings would give them in that ring"
        text += "."
        if outer_pile:
            text += (f" They pile up at the far end {'as well' if inner_pile else 'instead'}: {_pct(M['ss_outer2'], A['n_ss'])} of them are in "
                     f"the two outermost rings ({_rng(e[-3], e[-1], 'km')}), and the last ring holds "
                     f"<b class='num'>{_times(M['ss_last_ratio'])}</b> its random count.")
        if M["ss_dev"] > 0.20:
            text += " They are not random crossings" + (": the box below takes the two pile-ups in turn." if inner_pile and outer_pile else ".")
        take.append(text + "</p>")
        if inner_pile or outer_pile:
            piles = _pile_ups(A, inner_pile, outer_pile)
    also = ""
    if one:
        also = (
            "<div class='also wide'><div class='eyebrow'>How to read this count</div>"
            "<p>Each pair is in the file once, at its closest pass in the window. Where a pair passes more than once, the smallest of "
            f"its passes is the one kept, which pulls the counts toward small miss distances.{lean} "
            "This page cannot size that pull: the dropped passes are not stored.</p></div>"
        )
    kinds = bool(split and S and S["two_kinds"])
    head = ["Ring (km)", SERIES_NAME["oth"] if split else "Encounters", "If random"]
    if split:
        head += [SERIES_NAME["ss"], "Starlink × Starlink if random"]
    if kinds:
        head += ["Starlink × Starlink, same height", "Starlink × Starlink, different heights"]
    rows = []
    for i in range(20):
        r = [_rng(e[i], e[i + 1], ""), _i(M["base"][i]), _i(M["exp"][i])]
        if split:
            r += [_i(M["ss"][i]), _i(M["exp_ss"][i])]
        if kinds:
            r += [_i(S["same_miss"][i]), _i(S["diff_miss"][i])]
        rows.append(r)
    shows = (
        f"Encounters counted in rings of {_num(w)} km of miss distance, out to the {_num(thr)} km screening limit"
        + (" (each pair once, at its closest pass). " if one else ". ") +
        "If objects crossed each other's paths at random, a pass would be equally likely anywhere in the disc "
        "around an object, so the count in each ring would grow in step with the ring's area. The dashed line is that count."
    )
    return _figure(no, "fig-miss", "How close the passes are", shows,
                   _series_legend(A, [("dash", ref_name)]), plot, take, also + piles + _numbers(_table(head, rows)))


def fig_speed(A: dict, no: int, evidence: dict) -> str:
    S = A["speed"]
    e = S["edges"]
    nb = len(e) - 1
    split = A["split"]
    tips = []
    for i in range(nb):
        rows = [("oth", _i(S["oth"][i]), SERIES_NAME["oth"]), ("ss", _i(S["ss"][i]), SERIES_NAME["ss"])] if split \
            else [("oth", _i(S["all"][i]), "encounters")]
        tips.append(_tip(f"Closing speed {_rng(e[i], e[i + 1], 'km/s')}", rows))
    plot = columns_chart(
        e, _series(A, S), mode="stacked",
        x_ticks=[(v, _num(v)) for v in e if v % 2 == 0],
        x_title="Closing speed at closest approach (km/s)", y_title="Encounters per 1 km/s",
        tips=tips, aria="Histogram of closing speed in 1 km/s bands",
    )
    m = S["mode"]
    take = [
        f"<p>The busiest band is <b class='num'>{_rng(e[m], e[m + 1], 'km/s')}</b> with {_i(S['all'][m])} {_plural(S['all'][m], 'encounter')} "
        f"({_pct(S['all'][m], A['n'])}). {_pct(S['ge10'], A['n'])} of all encounters close at 10 km/s or more; "
        f"the median is {S['median']:.1f} km/s and the fastest {S['max']:.1f} km/s.</p>"
    ]
    v = evidence.get("median_speed")
    if v:
        take.append(
            f"<p>For scale: the {_i(evidence['objects'])} objects in the live run in section "
            f"<a href='#engine'>{{ENGINE_NO}}</a> move at a median {v:.1f} km/s, so two of them meeting head-on "
            f"would close at about {2 * v:.1f} km/s."
            + (f" Most encounters ({_pct(S['ge10'], A['n'])} at 10 km/s or more) are therefore objects on steeply crossing orbits, "
               "not objects travelling together." if S["ge10"] > 0.5 * A["n"] else "")
            + "</p>"
        )
    if split and min(A["n_ss"], A["n_oth"]) >= 100:
        if S["median_ss"] < S["median_oth"] - 0.5:
            take.append(
                f"<p>Starlink × Starlink pairs close more slowly: a median of {S['median_ss']:.1f} km/s "
                f"against {S['median_oth']:.1f} km/s for other pairs.</p>"
            )
        elif S["median_ss"] > S["median_oth"] + 0.5:
            take.append(
                f"<p>Starlink × Starlink pairs close faster: a median of {S['median_ss']:.1f} km/s "
                f"against {S['median_oth']:.1f} km/s for other pairs.</p>"
            )
    head = ["Band (km/s)"] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else []) + ["All"]
    rows = [[_rng(e[i], e[i + 1], "")] + ([_i(S["oth"][i]), _i(S["ss"][i])] if split else []) + [_i(S["all"][i])]
            for i in range(nb)]
    shows = "Encounters per 1 km/s of relative speed between the two objects at their closest approach."
    return _figure(no, "fig-speed", "How fast the objects close", shows, _series_legend(A), plot, take,
                   _numbers(_table(head, rows)))


def _hour_ticks(A: dict) -> list[tuple[float, str]]:
    """Ticks for the time axis, in hours or (for a short span) minutes."""
    unit, scale = A["tunit"]
    total = A["hours"] * scale
    if unit == "h" and total >= 48:
        step = 12.0
    elif unit == "h" and total >= 24:
        step = 6.0
    else:
        step = _ticks(total, 6)[0][1]
    return [(float(v) / scale, _tick_label(float(v))) for v in np.arange(0.0, total + 1e-9, step)]


TIME_UNIT = {"h": ("Hour", "Hours"), "min": ("Minute", "Minutes"), "s": ("Second", "Seconds")}


def _window_label(A: dict) -> str:
    unit = TIME_UNIT[A["tunit"][0]][1]
    if A["window_known"]:
        return f"{unit} into the forecast window (0 = {A['t0']:%d %b %Y %H:%M} UTC)"
    return f"{unit} after the first closest approach in the file ({A['t0']:%d %b %Y %H:%M:%S} UTC)"


def _window_word(A: dict) -> str:
    """'the forecast window' when the run summary gives one, else the file's own span."""
    return "the forecast window" if A["window_known"] else "the time the file spans"


def _trange(A: dict, lo: float, hi: float) -> str:
    unit, scale = A["tunit"]
    return f"{TIME_UNIT[unit][0]} {_num(lo * scale)}–{_num(hi * scale)}"


def _one_per_pair_note(A: dict, raw: int | None) -> str:
    """What the alert file holds, said from the file itself."""
    text = (f"The engine keeps one row for each pair of objects, at the pair's closest pass in the window, and drops the pair's "
            f"other passes. This file shows it: its {_i(A['n'])} rows are {_i(A['pairs'])} different pairs")
    if raw and raw > A["n"]:
        text += f", left from {_i(raw)} detections"
    return text + "."


def fig_hourly(A: dict, no: int, close_no: int, run: dict | None = None) -> str:
    Tm, S = A["time"], A["shell"]
    e = Tm["edges"]
    nb = len(e) - 1
    split = A["split"]
    one = A["one_per_pair"]
    tail_text = ""
    what = "closest passes" if one else "encounters"
    miss_ref = (f"; <a href='#fig-miss'>figure {A['fig_no']['miss']}</a> explains the split" if _kinds_explained(A)
                else f": orbit sizes within {_num(SAME_HEIGHT_KM)} km of each other")
    # The dashed line: Starlink × Starlink pairs at the same height, when the
    # catalogue could tell the two kinds apart and that is where the rise is.
    part = bool(split and S and S["two_kinds"] and S["same_rising"])
    tips = []
    for i in range(nb):
        rows = [("oth", _i(Tm["oth"][i]), SERIES_NAME["oth"]), ("ss", _i(Tm["ss"][i]), SERIES_NAME["ss"])] if split \
            else [("oth", _i(Tm["oth"][i] + Tm["ss"][i]), what)]
        if part:
            rows.append(("ss ref", _i(S["same_ph"][i]), PART_NAME))
        tips.append(_tip(f"{_trange(A, e[i], e[i + 1])}, {what} an hour", rows))
    series = [("oth", SERIES_NAME["oth"], Tm["oth"]), ("ss", SERIES_NAME["ss"], Tm["ss"])] if split \
        else [("oth", "All pairs", Tm["oth"] + Tm["ss"])]
    if part:
        series.append(("ss part", PART_NAME, S["same_ph"]))
    plot = line_chart(e, series, x_ticks=_hour_ticks(A), x_title=_window_label(A),
                      y_title=f"{what.capitalize()} an hour", tips=tips,
                      aria=f"Line chart of {what} in each part of the forecast window")
    q = _hspan(Tm["q"])
    blk = _hspan(Tm["blk"])
    take = []
    if not Tm["testable"]:
        span_h = A["hours"] if A["window_known"] else A["span_h"]
        over = f"over {_hspan(span_h)}" if span_h > 0 else "at one moment"
        take.append(f"<p>{_i(A['n'])} {_plural(A['n'], 'encounter')} {over} is too few to read a trend from; "
                    "the chart shows the counts as they are.</p>")
    elif split:
        o0, o1 = Tm["r_oth"]
        s0, s1 = Tm["r_ss"]
        take.append(
            f"<p>Other pairs {'stay level' if Tm['oth_level'] else 'do not stay level'}: <b class='num'>{_i(o0)}</b> an hour in the first "
            f"{q} and <b class='num'>{_i(o1)}</b> in the last {q}. "
            f"Starlink × Starlink {'climbs' if Tm['ss_rising'] else 'goes'} from <b class='num'>{_i(s0)}</b> to "
            f"<b class='num'>{_i(s1)}</b> an hour.</p>"
        )
        if Tm["oth_level"] and Tm["ss_rising"]:
            steps = len(Tm["changes"])
            k = Tm["rise_from"]
            rates = [_i(c / Tm["blk"]) for c in Tm["blk_ss"]]
            if k == 0:
                shape = f"It is higher in every {blk} block than in the block before."
            elif k <= steps // 2 and Tm["lead_level"]:
                lead = " and ".join([", ".join(rates[:k]), rates[k]]) if k > 1 else f"{rates[0]} and {rates[1]}"
                shape = (f"It is level over the first {_hspan((k + 1) * Tm['blk'])} ({lead} an hour, in {blk} blocks), "
                         f"then higher in each of the next {steps - k} blocks than in the block before.")
            else:
                shape = (f"It is higher than the block before in {Tm['n_rise']} of the {steps} steps from one {blk} block to the next"
                         + (f", and lower in {Tm['n_fall']}" if Tm["n_fall"] else "") + ".")
            text = (f"<p>Only the Starlink × Starlink line rises. {shape} "
                    "<span class='dim'>(Higher, lower or level: whether the change is more than twice its chance spread for counts of this size.)</span>")
            if run and run.get("objects"):
                text += f" The same {_i(run['objects'])} objects are propagated for the whole window, so the rise is not more satellites."
            take.append(text + "</p>")
            if part and S["rise_share"] is not None and S["rise_share"] >= 0.5:
                a0, a1 = S["same_ends"]
                d0, d1 = S["diff_ends"]
                take.append(
                    f"<p><b>The rise is in pairs at the same height</b> (the dashed line{miss_ref}). "
                    f"They go from <b class='num'>{_i(a0 / Tm['q'])}</b> an hour in the first {q} to <b class='num'>{_i(a1 / Tm['q'])}</b> in the last, "
                    + (f"which is {S['rise_share'] * 100:.1f}% of the rise in the Starlink × Starlink line. " if S["rise_share"] < 0.9995
                       else "which accounts for the whole rise in the Starlink × Starlink line. ")
                    + (f"Starlink pairs at different heights change little: {_i(d0 / Tm['q'])} and {_i(d1 / Tm['q'])} an hour. "
                       if S["diff_level"] else
                       f"Starlink pairs at different heights go from {_i(d0 / Tm['q'])} to {_i(d1 / Tm['q'])} an hour. ")
                    + f"<a href='#fig-close'>Figure {close_no}</a> looks at the closest of them.</p>"
                )
            else:
                take.append(f"<p><a href='#fig-close'>Figure {close_no}</a> looks at where the rise sits.</p>")
        if Tm["tail_step"]:
            t_rate, b_rate, _ = Tm["tail_ss"]
            before = _hspan(Tm["before_h"])
            if Tm["tail_is_orbit"]:
                text = (f"<p>The last {_hspan(Tm['tail_h'])} of the window are one orbit of a typical Starlink satellite "
                        f"(the median period in the cached catalogue is {Tm['period_min']:.1f} min). In that last orbit Starlink × Starlink "
                        f"steps up to <b class='num'>{_i(t_rate)}</b> an hour, from {_i(b_rate)} in the {before} before.")
                if Tm["prev_ratio"] is not None and Tm["prev_ratio"] <= 1.15:
                    text += (f" Most of the step sits inside that last orbit: the orbit before it runs at {_i(Tm['prev_rate'])} an hour, "
                             f"{Tm['prev_ratio']:.2f}× the {_i(Tm['base_rate'])} of the hours before that.")
            else:
                text = (f"<p>In the last {_hspan(Tm['tail_h'])} Starlink × Starlink steps up to <b class='num'>{_i(t_rate)}</b> an hour, "
                        f"from {_i(b_rate)} in the {before} before.")
            if S and S["tail_same"][2] is not None and S["tail_diff"][2] is not None:
                ts, td = S["tail_same"], S["tail_diff"]
                text += (f" The step is in same-height pairs: they run at {_i(ts[0])} an hour against {_i(ts[1])} in the {before} before "
                         f"({ts[2]:.2f}×), while different-height Starlink pairs stay at {_i(td[0])} against {_i(td[1])}." if S["tail_in_same"]
                         else f" Same-height pairs run at {_i(ts[0])} an hour against {_i(ts[1])} in the {before} before, "
                              f"different-height Starlink pairs at {_i(td[0])} against {_i(td[1])}.")
            rw, rc = Tm["tail_ss_wide"][2], Tm["tail_ss_close"][2]
            if rw is not None and rc is not None:
                text += (f" It is in the wider passes: {rw:.2f}× at 1 km and over, {rc:.2f}× under 1 km." if rc <= rw - 0.2
                         else f" It is {rw:.2f}× at 1 km and over and {rc:.2f}× under 1 km.")
            ro = Tm["tail_oth"]
            if ro[2] is not None:
                text += (f" Other pairs barely move ({_i(ro[0])} an hour against {_i(ro[1])})." if abs(ro[2] - 1) <= 0.10
                         else f" Other pairs go from {_i(ro[1])} to {_i(ro[0])} an hour.")
            if not Tm["tail_fits_rule"]:
                text += " This page does not test what causes that step."
            tail_text = text + "</p>"
            if not (one and Tm["tail_fits_rule"]):
                take.append(tail_text)
                tail_text = ""
    else:
        o0 = Tm["r_oth"][0] + Tm["r_ss"][0]
        o1 = Tm["r_oth"][1] + Tm["r_ss"][1]
        take.append(f"<p>{_i(o0)} {_plural(o0, 'encounter')} an hour in the first {q} and {_i(o1)} in the last {q}.</p>")
    also = ""
    if one and A["n"] > 1:
        raw = int(run["raw_detections"]) if run and run.get("raw_detections") else None
        also = "<div class='also wide'><div class='eyebrow'>How to read this count</div>"
        if Tm["tail_fits_rule"]:
            # The box runs to several paragraphs in this case, so its take-away comes first.
            also += ("<p class='gist'>In short: the chart counts each pair once, at its closest pass, so it shows when closest passes fall "
                     "and not how many passes happen in each hour; the step up at the end of the window is a likely effect of that "
                     "counting rule on pairs at the same height.</p>")
        also += (f"<p>{_one_per_pair_note(A, raw)} So the chart shows when pairs' closest passes fall. It does not show how many passes "
                 "happen in each hour: a pair that passes several times is on the chart once.</p>")
        if tail_text:
            also += tail_text.replace("<p>", "<p><b>The step at the end of the window.</b> ", 1)
        if Tm["tail_fits_rule"]:
            before = _hspan(Tm["before_h"])
            also += (
                "<p><b>A likely effect of the one-row-per-pair rule.</b> "
                "Two satellites at the same height have the same period"
                + (f" (for the same-height pairs here the two periods differ by a median {S['dp_same_s']:.2f} s)" if S["dp_same_s"] is not None else "")
                + ", so where their orbits cross they come back to the crossing together, orbit after orbit. "
                "For a pair that is still closing when the window ends, the last pass is the closest so far, so its row lands in the last orbit; "
                "a longer window would have replaced it with a later, closer pass. The data fits: the step is in same-height pairs and not in "
                "different-height ones, most of it sits inside the last orbit, it is in the wider passes and not in those under 1 km, and other pairs do not show it. "
                "The run does not store the passes it dropped, so this page cannot check the rule's part directly.</p>"
            )
            # The same rule at the other end: a pair already moving apart when
            # the window opens would land in the first orbit.
            hs = Tm["head_ss"]
            if hs[2] is not None:
                start = (f" Starlink × Starlink runs at {_i(hs[0])} an hour in the first {_hspan(Tm['tail_h'])} and {_i(hs[1])} in the {before} after")
                if hs[2] <= 1.10 and S["head_same_n"] <= 0.10 * max(S["head_ss_n"], 1):
                    also += (
                        "<p><b>No matching step at the start.</b> By the same rule a pair that is already moving apart when the window opens "
                        f"would land in the first orbit, yet{start}. Same-height pairs are still scarce then "
                        f"({_i(S['head_same_n'])} {_plural(S['head_same_n'], 'row')} in the first orbit against {_i(S['tail_same_n'])} in the last), "
                        "so a step among them would not show. The end step therefore needs the build-up of same-height pairs through the forecast "
                        f"(<a href='#fig-close'>figure {close_no}</a>) as well as the rule.</p>"
                    )
                else:
                    also += f"<p><b>The start of the window.</b>{start}.</p>"
        also += "</div>"
    unit_word = TIME_UNIT[A["tunit"][0]][0]
    head = [unit_word] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else [what.capitalize()])
    if part:
        head += ["Starlink × Starlink, same height", "Starlink × Starlink, different heights"]
    scale = A["tunit"][1]
    rows = [[f"{_num(e[i] * scale)}–{_num(e[i + 1] * scale)}"] + ([_i(Tm["oth"][i]), _i(Tm["ss"][i])] if split
                                                             else [_i(Tm["oth"][i] + Tm["ss"][i])])
            + ([_i(S["same_ph"][i]), _i(S["diff_ph"][i])] if part else []) for i in range(nb)]
    each = "hour" if Tm["hb"] == 1 else f"{_hspan(Tm['hb'])} step"
    if one:
        shows = (f"Each pair of objects is counted once, at its closest pass in the window. The chart shows how many of those closest passes "
                 f"fall in each {each} of {_window_word(A)}, as a rate per hour.")
        title = "When each pair's closest pass falls"
    else:
        shows = f"Encounters in each {each} of {_window_word(A)}, placed at their time of closest approach, as a rate per hour."
        title = "When the encounters happen"
    if part:
        shows += (" The dashed line is the part of the Starlink × Starlink line made by pairs at the same height "
                  f"(orbit sizes within {_num(SAME_HEIGHT_KM)} km of each other in the cached catalogue).")
    return _figure(no, "fig-hourly", title, shows, "", plot, take,
                   also + _numbers(_table(head, rows)))


def fig_close(A: dict, no: int) -> str:
    C = A["close"]
    e = C["edges"]
    nb = len(e) - 1
    split = A["split"]
    one = A["one_per_pair"]
    thr = A["thr"]
    blk = _hspan(C["blk"])
    tips = []
    for i in range(nb):
        rows = [("oth", _i(C["oth"][i]), SERIES_NAME["oth"]), ("ss", _i(C["ss"][i]), SERIES_NAME["ss"])] if split \
            else [("oth", _i(C["oth"][i] + C["ss"][i]), "encounters under 1 km")]
        tips.append(_tip(f"{_trange(A, e[i], e[i + 1])}, closest pass under 1 km", rows))
    plot = columns_chart(
        e, _series(A, C), mode="grouped", x_ticks=_hour_ticks(A),
        x_title=_window_label(A), y_title=f"{'Pairs' if one else 'Encounters'} under 1 km per {blk}",
        tips=tips, aria=f"Columns of encounters under 1 km in each {blk} block of the window",
    )
    span = _hspan(C["span"])
    take = []
    cause_shown = False
    if not A["lt1"]:
        take.append("<p>No encounter in this file passes under 1 km.</p>")
    elif split:
        s0, s1 = C["ss_ends"]
        o0, o1 = C["oth_ends"]
        take.append(
            f"<p>Of the {_i(A['lt1'])} {_plural(A['lt1'], 'encounter')} under 1 km, <b class='num'>{_i(A['lt1_ss'])}</b> "
            f"({_pct(A['lt1_ss'], A['lt1'])}) are Starlink × Starlink. In the first {span} there are "
            f"<b class='num'>{_i(s0)}</b> of them against {_i(o0)} for other pairs; in the last {span} there are "
            f"<b class='num'>{_i(s1)}</b> against {_i(o1)}. Other pairs stay between {_i(C['oth_min'])} and "
            f"{_i(C['oth_max'])} per {blk} block throughout.</p>"
        )
        S = A["shell"]
        same = ""
        if S and S["two_kinds"] and S["inner_is_same"]:
            same = (f", it is in pairs of satellites at the same height ({_pct(S['lt1_same'], S['lt1'])} of the Starlink × Starlink pairs "
                    "under 1 km" + (f", <a href='#fig-miss'>figure {A['fig_no']['miss']}</a>)" if _kinds_explained(A) else ")"))
        g, go = C["ss_growth"], C["outer_growth"]
        if g and go and g >= 2 and g > 1.5 * go and C["oth_steady"]:
            cause_shown = True
            take.append(
                "<p class='cause'>A likely cause: the forecast flies every satellite on its last published element set, "
                "with none of the station-keeping burns its operator will make. Satellites that are held apart in orbit "
                f"then drift together on paper as the forecast runs. The data fits: the growth is in Starlink × Starlink only{same}, "
                f"and it is steepest at the smallest distances (<span class='num'>{g:.0f}×</span> under 1 km, "
                f"<span class='num'>{go:.1f}×</span> between {_num(thr - 1)} and {_num(thr)} km, first {span} to last {span}).</p>"
                "<p>So read a late Starlink × Starlink close pass as a prompt to look again with fresh elements, not as a forecast near-miss.</p>"
            )
    else:
        take.append(f"<p>{_i(A['lt1'])} {_plural(A['lt1'], 'encounter passes', 'encounters pass')} under 1 km ({_pct(A['lt1'], A['n'])} of all).</p>")
    also = ""
    if one and split and A["lt1"] > 1:
        subject = f"the {C['ss_growth']:.0f}× growth describes" if cause_shown else "the columns describe"
        also = (
            "<div class='also wide'><div class='eyebrow'>How to read this count</div>"
            "<p>Each pair is counted once, at its closest pass in the window, because the engine keeps one row per pair. "
            "A pair that comes under 1 km on several orbits is on the chart once, and a pair that is still closing when the window ends "
            f"is counted at its last pass. So {subject} where pairs' closest passes fall in the window. "
            f"It is not the number of passes under 1 km in each {blk} block: the run does not store the passes it dropped, "
            "so this page cannot give that number.</p></div>"
        )
    head = [_trange(A, 0, 0).split()[0] + "s"] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else ["Under 1 km"])
    scale = A["tunit"][1]
    rows = [[f"{_num(e[i] * scale)}–{_num(e[i + 1] * scale)}"] + ([_i(C["oth"][i]), _i(C["ss"][i])] if split
                                                             else [_i(C["oth"][i] + C["ss"][i])]) for i in range(nb)]
    shows = (f"Only the pairs whose closest pass is under 1 km, counted in {blk} blocks of {_window_word(A)} at the time of that pass."
             if one else f"Only the encounters under 1 km, counted in {blk} blocks of {_window_word(A)}.")
    through = "the forecast" if A["window_known"] else "the file's time span"
    title = (f"Pairs whose closest pass is under 1 km, through {through}" if one
             else f"Encounters under 1 km through {through}")
    return _figure(no, "fig-close", title, shows, _series_legend(A), plot, take,
                   also + _numbers(_table(head, rows)))


def fig_types(A: dict, no: int) -> str:
    Ty = A["types"]
    split = A["split"]
    rows = []
    for r in Ty["rows"]:
        segs = [("oth", r["oth"]), ("ss", r["ss"])] if split else [("oth", r["total"])]
        tip_rows = ([("oth", _i(r["oth"]), SERIES_NAME["oth"]), ("ss", _i(r["ss"]), SERIES_NAME["ss"])] if split
                    else [("oth", _i(r["total"]), "encounters")])
        tip_rows.append(("", _i(r["lt1"]), "of the total under 1 km"))
        rows.append({"label": r["label"], "segs": segs, "tip": _tip(r["label"], tip_rows)})
    plot = hbar_chart(rows, x_title="Encounters", aria="Bar chart of encounters by the types of the two objects")
    top = Ty["rows"][0]
    take = [f"<p><b>{_e(top['label'])}</b> is {_pct(top['total'], A['n'])} of all encounters ({_i(top['total'])})."]
    if split and top["ss"]:
        take[0] += f" {_pct(top['ss'], top['total'])} of those are Starlink × Starlink."
        others = sorted(Ty["rows"], key=lambda r: -r["oth"])
        if len(others) > 1:
            take[0] += (f" Leaving Starlink × Starlink out, the largest groups are {_e(others[0]['label'].lower())} "
                        f"({_i(others[0]['oth'])}) and {_e(others[1]['label'].lower())} ({_i(others[1]['oth'])}).")
        else:
            take[0] += f" Leaving them out, {_i(others[0]['oth'])} remain."
    take[0] += "</p>"
    if Ty["any_debris"]:
        take.append(
            f"<p>{_pct(Ty['any_debris'], A['n'])} of all encounters ({_i(Ty['any_debris'])}) involve at least one piece of debris."
            + (f" In {_i(Ty['debris_debris'])} both objects are debris. Debris cannot manoeuvre, so in those neither object can move out of the way."
               if Ty["debris_debris"] else "") + "</p>"
        )
    if split:
        take.append(f"<p>{_pct(A['n_any_star'], A['n'])} of all encounters involve at least one Starlink satellite.</p>")
    head = ["Pair of types", "Encounters"] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else []) + ["Under 1 km"]
    trs = [[_e(r["label"]), _i(r["total"])] + ([_i(r["oth"]), _i(r["ss"])] if split else []) + [_i(r["lt1"])]
           for r in Ty["rows"]]
    shows = ("Encounters by the catalogue's type for each of the two objects: payload (a satellite, working or not), "
             "rocket body, debris, or unknown.")
    return _figure(no, "fig-types", "Who meets whom", shows, _series_legend(A), plot, take,
                   _numbers(_table(head, trs)))


def fig_altitude(A: dict, no: int) -> str:
    Al = A["alt"]
    e = Al["edges"]
    nb = len(e) - 1
    split = A["split"]
    tips = []
    for i in range(nb):
        rows = [("oth", _i(Al["oth"][i]), SERIES_NAME["oth"]), ("ss", _i(Al["ss"][i]), SERIES_NAME["ss"])] if split \
            else [("oth", _i(Al["oth"][i] + Al["ss"][i]), "encounters")]
        tips.append(_tip(f"Altitude {_i(e[i])}–{_i(e[i + 1])} km", rows))
    span = e[-1] - e[0]
    step = 250 if span > 1200 else (100 if span > 400 else 50)
    first = math.ceil(e[0] / step) * step
    totals = Al["oth"] + Al["ss"]
    peak = int(np.argmax(totals))
    plot = columns_chart(
        e, _series(A, Al), mode="stacked",
        x_ticks=[(float(v), _i(v)) for v in np.arange(first, e[-1] + 1e-9, step)],
        x_title="Altitude at closest approach (km)", y_title="Encounters per 25 km shell",
        tips=tips, aria="Histogram of encounters by altitude in 25 km shells",
        annot=[(peak, len(_series(A, Al)) - 1, f"{_i(e[peak])}–{_i(e[peak + 1])} km: {_i(totals[peak])}", "right")],
    )
    lo, hi = Al["band"]
    # When one band dwarfs the rest, the other shells are slivers on the shared
    # scale. Draw them again without that band, on a scale of their own.
    k0 = int(np.searchsorted(e, lo))
    k1 = int(np.searchsorted(e, hi))
    rest = totals.copy()
    rest[k0:k1] = 0
    if Al["in_band"] >= 0.5 * A["n"] and int((rest > 0).sum()) >= 5 and rest.max() * 4 <= totals.max():
        oth2, ss2 = Al["oth"].copy(), Al["ss"].copy()
        oth2[k0:k1] = 0
        ss2[k0:k1] = 0
        peak2 = int(np.argmax(rest))
        zoom = columns_chart(
            e, _series(A, {"oth": oth2, "ss": ss2}), mode="stacked",
            x_ticks=[(float(v), _i(v)) for v in np.arange(first, e[-1] + 1e-9, step)],
            x_title="Altitude at closest approach (km)", y_title="Encounters per 25 km shell (own scale)",
            tips=[tips[i] if not k0 <= i < k1 else _tip(f"Altitude {_i(e[i])}–{_i(e[i + 1])} km", [("", "not drawn", "in this panel")])
                  for i in range(nb)],
            aria=f"The same histogram without the {_i(lo)} to {_i(hi)} km shells, on its own scale",
            annot=[(peak2, len(_series(A, Al)) - 1, f"{_i(e[peak2])}–{_i(e[peak2 + 1])} km: {_i(rest[peak2])}", "right")],
            gap=(k0, k1, f"{_i(lo)}–{_i(hi)} km not drawn here ({_i(Al['in_band'])})"),
            H=250,
        )
        plot += (f"<p class='sub'>The same shells again without {_i(lo)}–{_i(hi)} km, on a scale of their own "
                 f"(the tallest column here is {_i(rest.max())}, against {_i(totals.max())} above).</p>" + zoom)
    take = [
        f"<p><b class='num'>{_pct(Al['in_band'], A['n'])}</b> of all encounters ({_i(Al['in_band'])}) happen between "
        f"<b class='num'>{_i(lo)}</b> and <b class='num'>{_i(hi)} km</b>, a band {_i(hi - lo)} km deep.</p>"
    ]
    if split:
        text = (f"<p>{_pct(Al['in_band_ss'], A['n_ss'])} of Starlink × Starlink encounters are in that band. "
                f"So are {_pct(Al['in_band_oth'], A['n_oth'])} of the other pairs ({_i(Al['in_band_oth'])})")
        if Al["in_band_oth"]:
            text += f", and {_pct(Al['in_band_one_star'], Al['in_band_oth'])} of those involve one Starlink satellite"
        take.append(text + ".</p>")
    nlo, nhi, ncount = Al["next"]
    if ncount:
        take.append(
            f"<p>Outside the band the busiest shell is {_i(nlo)}–{_i(nhi)} km with {_i(ncount)} {_plural(ncount, 'encounter')}. "
            f"Encounters were found from {_i(Al['min'])} km up to {_i(Al['max'])} km.</p>"
        )
    head = ["Shell (km)"] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else []) + ["All"]
    trs = [[f"{_i(e[i])}–{_i(e[i + 1])}"] + ([_i(Al["oth"][i]), _i(Al["ss"][i])] if split else [])
           + [_i(Al["oth"][i] + Al["ss"][i])] for i in range(nb) if Al["oth"][i] + Al["ss"][i] > 0]
    shows = ("Encounters per 25 km shell of altitude above the Earth's surface at the moment of closest approach. "
             "Shells with no encounter are left out of the table below.")
    return _figure(no, "fig-altitude", "Where the encounters happen", shows, _series_legend(A), plot, take,
                   _numbers(_table(head, trs)))


def _lat_label(v: float) -> str:
    return "0°" if v == 0 else f"{abs(v):.0f}° {'N' if v > 0 else 'S'}"


def fig_latitude(A: dict, no: int, recheck: dict | None) -> str:
    La = A["lat"]
    e = La["edges"]
    nb = len(e) - 1
    split = A["split"]
    tips = []
    for i in range(nb):
        rows = [("oth", _i(La["oth"][i]), SERIES_NAME["oth"]), ("ss", _i(La["ss"][i]), SERIES_NAME["ss"])] if split \
            else [("oth", _i(La["oth"][i] + La["ss"][i]), "encounters")]
        tips.append(_tip(f"Latitude {_lat_label(e[i])} to {_lat_label(e[i + 1])}", rows))
    plot = columns_chart(
        e, _series(A, La), mode="grouped",
        x_ticks=[(float(v), _lat_label(v)) for v in np.arange(-90, 91, 30)],
        x_title="Latitude of the closest approach (south to north)", y_title="Encounters per 5° of latitude",
        tips=tips, aria="Histogram of encounters by latitude in 5 degree bands",
    )
    take = []
    enough = La["ss_n"] >= 2000 and La["oth_n"] >= 2000 if split else La["oth_n"] >= 2000
    if split:
        lo, hi, count = La["ss_peak"]
        text = (
            f"<p>Starlink × Starlink encounters bunch up at <b class='num'>{lo:.0f}° to {hi:.0f}°</b> north and south: "
            f"{_pct(count, La['ss_n'])} of them are in those two bands"
        )
        if hi < 90:
            text += f", and only {_pct(La['ss_beyond'], La['ss_n'])} are at any higher latitude"
        take.append(text + ".</p>")
        incl = np.asarray((recheck or {}).get("starlink_incl") or [], float)
        if enough and incl.size >= 100 and count >= 0.1 * La["ss_n"]:
            turn = np.where(incl <= 90, incl, 180 - incl)  # highest latitude each satellite reaches
            in_band = int(((turn >= lo) & (turn < hi)).sum())
            if in_band >= 0.3 * incl.size:
                take.append(
                    "<p class='cause'>A likely cause: a satellite's orbital inclination is the highest latitude it reaches, and "
                    f"{_i(in_band)} of the {_i(incl.size)} Starlink satellites in the cached catalogue have an inclination that puts "
                    f"their turning point between {lo:.0f}° and {hi:.0f}°. Satellites of one shell all turn back at the same latitude, "
                    "so that is where their paths bunch together.</p>"
                )
    lo, hi, count = La["oth_peak"]
    who = "Other pairs" if split else "Encounters"
    text = (f"<p>{who} are most frequent at <b class='num'>{lo:.0f}° to {hi:.0f}°</b> north and south "
            f"({_pct(count, La['oth_n'])} of them). {_pct(La['oth_ge70'], La['oth_n'])} of them happen above 70° latitude")
    if split:
        text += f", against {_pct(La['ss_ge70'], La['ss_n'])} of Starlink × Starlink encounters"
    take.append(text + ".</p>")
    head = ["Latitude band"] + ([SERIES_NAME["oth"], SERIES_NAME["ss"]] if split else ["Encounters"])
    trs = [[f"{_lat_label(e[i])} to {_lat_label(e[i + 1])}"] + ([_i(La["oth"][i]), _i(La["ss"][i])] if split
                                                                else [_i(La["oth"][i] + La["ss"][i])]) for i in range(nb)]
    shows = ("Encounters per 5° band of latitude, from the south pole on the left to the north pole on the right. "
             "Latitude is geocentric, worked out from the position the engine stored for each closest approach.")
    return _figure(no, "fig-latitude", "At which latitudes", shows, _series_legend(A), plot, take,
                   _numbers(_table(head, trs)))


def fig_debris(A: dict, no: int) -> str:
    D = A["debris"]
    rows = []
    for r in D["rows"]:
        tip = _tip(r["name"], [
            ("oth", _i(r["total"]), "encounters with debris of this family"),
            ("", _i(r["same"]), "between two of its own pieces"),
            ("", _i(r["fragments"]), "distinct pieces involved"),
            ("", _i(r["lt1"]), "under 1 km"),
        ])
        rows.append({"label": r["name"], "segs": [("oth", r["total"])], "tip": tip})
    plot = hbar_chart(rows, x_title="Encounters that involve debris of the family", label_w=186,
                      aria="Bar chart of encounters by debris family")
    a = D["rows"][0]
    take = [
        f"<p>Debris catalogued as <b>{_e(a['name'])}</b> takes part in <b class='num'>{_i(a['total'])}</b> {_plural(a['total'], 'encounter')} "
        f"({_pct(a['total'], A['n'])} of all), spread over {_i(a['fragments'])} separate {_plural(a['fragments'], 'piece')}."
    ]
    if len(D["rows"]) > 1:
        b = D["rows"][1]
        take[0] += f" <b>{_e(b['name'])}</b> follows with {_i(b['total'])}."
    take[0] += "</p>"
    if a["same"]:
        take.append(
            f"<p>{_i(a['same'])} of the {_e(a['name'])} encounters ({_pct(a['same'], a['total'])}) are two pieces of that "
            "same family passing each other.</p>"
        )
    text = (f"<p>{_i(D['named'])} of the {_i(D['any_debris'])} {_plural(D['any_debris'], 'encounter')} that involve debris include a piece "
            f"from one of {_i(D['families'])} {_plural(D['families'], 'family', 'families')} named this way.")
    rest = D["any_debris"] - D["named"]
    if rest:
        text += (f" The other {_i(rest)} involve only debris with other names"
                 + (f", such as {_e(D['other_example'])}" if D["other_example"] else "") + ".")
    if len(D["lead"]) == 3:
        text += (f" The three largest families alone are in {_i(D['lead_union'])} "
                 f"({_pct(D['lead_union'], D['any_debris'])} of the {_i(D['any_debris'])})")
        text += (", so debris from a few parent objects supplies most of the debris traffic." if D["lead_union"] > 0.5 * D["any_debris"]
                 else ".")
    take.append(text + "</p>")
    head = ["Debris family", "Encounters", "Between its own pieces", "Pieces involved", "Under 1 km"]
    trs = [[_e(r["name"]), _i(r["total"]), _i(r["same"]), _i(r["fragments"]), _i(r["lt1"])] for r in D["rows"]]
    shows = (f"{_i(D['objects_named'])} of the {_i(D['objects'])} debris objects in the alert file are catalogued under the name of a "
             f"parent object followed by DEB, as in {_e(a['name'])}. Here a family is all debris under one such name"
             + (f"; a name with more after DEB, such as {_e(D['suffix_example'])}, is counted with its parent" if D["suffix_example"] else "")
             + ". Each bar counts the encounters in which at least one of the two objects is debris of that family; "
             "an encounter between debris of two families counts once for each.")
    return _figure(no, "fig-debris", "Which debris families turn up most", shows, "", plot, take,
                   _numbers(_table(head, trs)))


# ---- performance ------------------------------------------------------------- #
def stage_figure(run: dict, no: int, private: bool = False) -> str:
    stages = [s for s in run.get("stages", []) if s.get("seconds") is not None]
    wall = float(run.get("wall_clock_seconds") or sum(s["seconds"] for s in stages))
    timed = sum(float(s["seconds"]) for s in stages)
    untimed = max(wall - timed, 0.0)
    stages = sorted(stages, key=lambda s: -float(s["seconds"]))
    top = stages[0]
    rest = timed - float(top["seconds"])
    top_name = STAGE_INFO.get(top["stage"], (top["stage"],))[0]

    def seg(cls: str, seconds: float, label: str) -> str:
        share = seconds / wall if wall else 0
        text = f"{share * 100:.1f}%"
        fits = share * 760 >= len(text) * 7.6 + 18  # at the narrowest layout
        title = f"{label}: {seconds:,.2f} s, {share * 100:.1f}%"
        return (f"<div class='{cls}{'' if fits else ' nolabel'}' style='flex:{max(share, 0.0001):.5f} 1 0' "
                f"title='{_e(title)}'>{text if fits else ''}</div>")

    bar = "<div class='seg' role='img' aria-label='Share of wall-clock time by stage'>" + seg("oth", float(top["seconds"]), top_name)
    if rest > 0:
        bar += seg("neutral", rest, "Other timed stages")
    if untimed > 0.005:
        bar += seg("untimed", untimed, "Outside the timed stages")
    bar += "</div>"
    legend_items = [("oth", f"{top_name}: {float(top['seconds']):,.1f} s")]
    if rest > 0:
        legend_items.append(("neutral", f"{len(stages) - 1} other timed stages: {rest:,.1f} s ({rest / wall * 100:.1f}%)"))
    if untimed > 0.005:
        legend_items.append(("untimed", f"Outside the timed stages: {untimed:,.1f} s ({untimed / wall * 100:.1f}%)"))

    max_s = float(top["seconds"])
    trs = []
    for s in stages:
        name, what, unit = STAGE_INFO.get(s["stage"], (s["stage"], "", "units/s"))
        if s["stage"] == "validation" and private:
            what = STAGE_VALIDATION_PRIVATE
        seconds = float(s["seconds"])
        rate = (f"{float(s['units_per_second']):,.0f} <span class='dim'>{unit or 'units/s'}</span>"
                if s.get("units") else "<span class='dim'>&ndash;</span>")
        trs.append(
            "<tr>"
            f"<td class='l t'><b>{_e(name)}</b> <code class='dim'>{_e(s['stage'])}</code><br><span class='dim'>{_e(what)}</span></td>"
            f"<td class='barcell'><span class='bar stage'><i style='width:{seconds / max_s * 100:.2f}%'></i></span></td>"
            f"<td>{seconds:,.2f}</td><td>{_share(seconds, wall)}</td><td>{rate}</td>"
            "</tr>"
        )
    if untimed > 0.005:
        trs.append(
            "<tr><td class='l t'><b>Outside the timed stages</b><br><span class='dim'>Wall clock minus the stages above</span></td>"
            f"<td class='barcell'><span class='bar stage'><i style='width:{untimed / max_s * 100:.2f}%;background:var(--neutral)'></i></span></td>"
            f"<td>{untimed:,.2f}</td><td>{_share(untimed, wall)}</td><td><span class='dim'>&ndash;</span></td></tr>"
        )
    table = (
        "<div class='scroll'><table><thead><tr><th class='l'>Stage</th><th class='l'>Seconds, to scale</th>"
        "<th>Seconds</th><th>Share of run</th><th>Rate</th></tr></thead><tbody>" + "".join(trs) +
        f"</tbody><tfoot><tr><td class='l t'><b>Whole run</b></td><td></td><td><b>{wall:,.2f}</b></td><td>100%</td><td></td></tr></tfoot>"
        "</table></div>"
    )
    read = (
        f"<p class='note'><b style='color:var(--text)'>What to take from it.</b> {_e(top_name)} takes "
        f"{float(top['seconds']) / wall * 100:.1f}% of the run"
    )
    if top.get("units"):
        unit = STAGE_INFO.get(top["stage"], ("", "", "units/s"))[2] or "units/s"
        read += (f": {_i(top['units'])} {unit.split('/')[0]} at {float(top['units_per_second']):,.0f} a second"
                 + (f" across {run['workers']} worker processes" if run.get("workers") else ""))
    read += (f". The other {len(stages) - 1} timed stages take {rest:,.1f} s together"
             + (f", and {untimed:,.1f} s of wall-clock time falls outside any timed stage" if untimed > 0.005 else "")
             + ". A dash in the rate column means the stage does not count units of work, so it has no rate.</p>")
    return (
        f"<figure class='fig' id='fig-stages' style='display:block'>"
        f"<div class='fhead'><span class='fno'>Figure {no}</span><h3>Where the {wall:,.1f} s went</h3></div>"
        f"<p class='shows'>The run's wall-clock time split by pipeline stage, from the engine's own profiler.</p>"
        f"{bar}{_legend(legend_items)}{table}{read}</figure>"
    )


def funnel(run: dict, A: dict) -> str:
    """State vectors -> detections -> one row per pair -> refined.

    When the run summary does not describe this alert file, every step comes
    from the run summary, so the row never mixes two runs.
    """
    same_run = A["run_matches"]
    kept = A["n"] if same_run else int(run.get("distinct_encounters") or 0)
    steps = []
    if run.get("state_vectors"):
        sub = "one object's position and velocity at one time step"
        if run.get("objects") and run.get("time_steps") and run["objects"] * run["time_steps"] == run["state_vectors"]:
            sub = f"{_i(run['objects'])} objects × {_i(run['time_steps'])} time steps"
        steps.append(("State vectors computed", _i(run["state_vectors"]), sub))
    raw = int(run.get("raw_detections") or 0)
    if raw:
        steps.append(("Detections", _i(raw),
                      f"a pair within {_num(float(run.get('threshold_km') or A['thr']))} km at one time step; "
                      "the same pair is detected again at every step and every pass where it comes that close"))
    if kept:
        sub = "each pair kept once, at its closest detection in the window"
        if raw > kept:
            sub += f"; the other {_i(raw - kept)} detections are dropped"
        if same_run and not A["one_per_pair"]:
            sub = f"rows in the alert file, for {_i(A['pairs'])} different pairs"
        steps.append(("Distinct pairs" if not same_run or A["one_per_pair"] else "Alert rows", _i(kept), sub))
    if same_run and A["refined"]:
        steps.append(("Refined", _i(A["refined"]),
                      "the pairs that were closest on the first, straight-line estimate, searched again with direct SGP4 calls"))
    cells = "".join(
        f"<div class='step'><div class='fk'>{k}</div><div class='fv'>{v}</div><div class='fs'>{s}</div></div>"
        for k, v, s in steps
    )
    cols = f" style='grid-template-columns:repeat({len(steps)},minmax(0,1fr))'" if len(steps) != 4 else ""
    return f"<div class='card'><h3>From state vectors to alert rows</h3><div class='funnel'{cols}>{cells}</div></div>"


# ---- closest encounters ------------------------------------------------------- #
def top_conjunctions_table(alerts: pd.DataFrame, limit: int, A: dict | None = None,
                           recheck: dict | None = None) -> str:
    top = alerts.nsmallest(limit, "miss_distance_km")
    if top.empty:
        return "<p class='note'>No encounters to list.</p>"
    has_types = {"type_1", "type_2"} <= set(top.columns)
    max_miss = float(top["miss_distance_km"].max()) or 1.0
    max_speed = float(alerts["relative_speed_km_s"].max()) or 1.0
    hours_into = dict(zip(alerts.index, A["hours_into"])) if A is not None else {}
    rc_rows = recheck["rows"] if recheck else {}

    def obj(name: object, norad: object, kind: object) -> str:
        glyph = _type_glyph(_norm_type(kind)) if has_types else ""
        return f"<span class='obj'>{glyph}{_e(name)}<span class='id'>{int(norad)}</span></span>"

    def band_of(km: float) -> tuple[str, str]:
        if km < 1:
            return "sev1", "Under 1 km"
        if km < 2.5:
            return "sev2", "1 to 2.5 km"
        return "sev3", "2.5 km and over"

    counts: dict[str, int] = {}
    for km in top["miss_distance_km"]:
        counts[band_of(float(km))[0]] = counts.get(band_of(float(km))[0], 0) + 1

    ncols = 8 + (1 if hours_into else 0) + (1 if recheck else 0)
    body, current = [], None
    for rank, (idx, r) in enumerate(top.iterrows(), start=1):
        km = float(r["miss_distance_km"])
        sev, sev_label = band_of(km)
        if sev != current:
            current = sev
            body.append(
                f"<tr class='band'><td colspan='{ncols}'><i class='sw {sev}'></i>"
                f"<b>{sev_label}</b>"
                + (f" &middot; {_i(counts[sev])} of the {_i(len(top))} rows shown" if len(top) > 1 else "") + "</td></tr>"
            )
        cells = [
            f"<td class='dim'>{rank}</td>",
            f"<td class='l'>{_e(r['tca_utc'])}</td>",
        ]
        if hours_into:
            cells.append(f"<td>{hours_into[idx]:.1f}</td>")
        cells += [
            f"<td class='l'>{obj(r['name_1'], r['norad_1'], r.get('type_1'))}</td>",
            f"<td class='l'>{obj(r['name_2'], r['norad_2'], r.get('type_2'))}</td>",
            f"<td class='l'><span class='bar {sev}'><i style='width:{km / max_miss * 100:.1f}%'></i></span>{_miss(km)}</td>",
        ]
        if recheck:
            rc = rc_rows.get(idx)
            if rc is None:
                cells.append("<td class='dim'>&ndash;</td>")
            else:
                mark = ""
                if rc["consistent"] is True:
                    mark = " <span class='ok' title='Consistent with the listed value'>&#10003;</span>"
                elif rc["consistent"] is False:
                    mark = " <span class='no' title='Not consistent with the listed value'>&#10007;</span>"
                cells.append(f"<td>{_miss(rc['live_km'])}{mark}</td>")
        speed = float(r["relative_speed_km_s"])
        cells += [
            f"<td><span class='bar spd'><i style='width:{speed / max_speed * 100:.1f}%'></i></span>{speed:.2f}</td>",
            f"<td>{float(r['altitude_km']):,.0f}</td>",
        ]
        body.append("<tr>" + "".join(cells) + "</tr>")

    head = "<th>#</th><th class='l'>Closest approach (UTC)</th>"
    if hours_into:
        head += ("<th title='Hours after the start of the forecast window'>Hours into forecast</th>"
                 if A["window_known"] else
                 "<th title='Hours after the earliest closest approach in the file'>Hours after the first approach</th>")
    head += "<th class='l'>Object 1</th><th class='l'>Object 2</th><th class='l'>Miss distance</th>"
    if recheck:
        head += "<th title='Recomputed when this page was built'>Live re-check</th>"
    head += "<th>Closing speed (km/s)</th><th>Altitude (km)</th>"
    return (
        "<div class='scroll'><table><thead><tr>" + head + "</tr></thead><tbody>"
        + "".join(body) + "</tbody></table></div>"
    )


def _recheck_phrase(recheck: dict) -> str:
    """'25 of the 25 closest listed miss distances are consistent ...', with a singular form."""
    ok, judged = recheck["consistent"], recheck["judged"]
    if judged == 1:
        return f"the closest listed miss distance {'is' if ok else 'is not'} consistent with a fresh SGP4 search"
    return f"{_i(ok)} of the {_i(judged)} closest listed miss distances are consistent with a fresh SGP4 search"


def closest_section(alerts: pd.DataFrame, A: dict, top: int, recheck: dict | None, close_no: int | None) -> str:
    rows = alerts.nsmallest(max(top, 0), "miss_distance_km")
    shown = len(rows)
    if not shown:
        return ("<p class='intro'>No rows were asked for in this table (<code>--top 0</code>). "
                f"The alert file holds {_i(A['n'])} {_plural(A['n'], 'encounter')}.</p>")
    ss_top = int(A["ss_mask"][alerts.index.get_indexer(rows.index)].sum())
    hours_in = A["hours_into"][alerts.index.get_indexer(rows.index)]
    late = int((hours_in >= A["hours"] * 2 / 3).sum())
    if A["n"] == 1:
        intro = "<p class='intro'>The one encounter in the alert file."
    elif shown == A["n"]:
        intro = f"<p class='intro'>All {_i(A['n'])} encounters in the alert file, ranked by miss distance."
    else:
        intro = (f"<p class='intro'>The {_i(shown)} closest of the {_i(A['n'])} encounters, ranked by miss distance."
                 if shown > 1 else f"<p class='intro'>The closest of the {_i(A['n'])} encounters.")
    if shown > 1:
        intro += (f" The bar in each row is the miss distance relative to the largest in this table "
                  f"({_miss(float(rows['miss_distance_km'].max()))})"
                  "<span class='k-spd'>; the grey bar is closing speed relative to the fastest encounter in the run</span>.")
    if A["refined"] is not None and "refined" in rows.columns:
        k = int(rows["refined"].astype(bool).sum())
        if shown == 1:
            intro += (" The engine refined it with direct SGP4 calls." if k else " The engine did not refine it; its miss distance is the straight-line estimate.")
        else:
            intro += (f" All {_i(shown)} were refined by the engine with direct SGP4 calls." if k == shown
                      else f" {_i(k)} of the {_i(shown)} {_plural(k, 'was', 'were')} refined by the engine with direct SGP4 calls; "
                           "the others keep the straight-line estimate.")
    intro += "</p>"

    notes = []
    if A["split"] and shown > 1:
        text = f"<b>{_i(ss_top)} of the {_i(shown)}</b> are Starlink × Starlink pairs"
        text += f", and {_i(late)} of the {_i(shown)} fall in the last third of {_window_word(A)}"
        if close_no and ss_top >= shown / 2 and late >= shown / 2:
            text += (f". Most of this table is therefore the group that <a href='#fig-close'>figure {close_no}</a> "
                     "says to read with care: late Starlink × Starlink passes")
        notes.append(text + ".")
    if recheck and recheck["checked"]:
        asked = recheck["asked"]
        which = ("both objects" if shown == 1 else
                 "both objects of each row" if asked == shown else f"both objects of each of the first {_i(asked)} rows")
        saved = f" (file saved {recheck['catalog_saved']:%Y-%m-%d %H:%M} UTC)" if recheck.get("catalog_saved") else ""
        text = (
            f"<b>Live re-check.</b> When this page was built, {which} were propagated again "
            f"with SGP4 from the cached catalogue{saved}, and the smallest separation near the listed time was searched in 0.1 ms steps. "
        )
        if recheck["judged"]:
            ok, judged = recheck["consistent"], recheck["judged"]
            lead = (f"<b>The listed distance{'' if shown == 1 else ' of the one refined row'} {'is' if ok else 'is not'}</b> consistent" if judged == 1
                    else f"<b>{_i(ok)} of {_i(judged)}</b> listed distances are consistent")
            text += (
                f"{lead} with that fresh minimum (&#10003;): "
                f"no smaller than it, and no larger than the engine's own {recheck['tolerance_s']:g} s search step allows "
                f"(closing speed × {recheck['tolerance_s'] / 2:g} s, at most {_miss(recheck['max_allow_km'])} here). "
            )
        text += (f"The largest difference between listed and recomputed is {_miss(recheck['max_abs_diff_km'])}." if recheck["checked"] > 1
                 else f"Listed and recomputed differ by {_miss(recheck['max_abs_diff_km'])}.")
        if recheck["judged"] and recheck["consistent"] < recheck["judged"]:
            text += (" Rows marked &#10007; do not agree. The re-check uses the catalogue cached on this machine now; "
                     "if it was refreshed after the run, newer element sets give different positions.")
        unjudged = recheck["checked"] - recheck["judged"]
        if unjudged:
            text += (f" {_i(unjudged)} recomputed {_plural(unjudged, 'row')} carry no mark: the engine did not refine "
                     f"{_plural(unjudged, 'it', 'them')}, so the listed value is a straight-line estimate and is not expected to match.")
        missing = asked - recheck["checked"]
        if missing:
            text += (f" {_i(missing)} {_plural(missing, 'row')} could not be re-checked (an object is no longer in the "
                     "cached catalogue's screened set) and show a dash.")
        if recheck["not_asked"]:
            text += (f" Only the first {_i(recheck['limit'])} rows are re-checked; the {_i(recheck['not_asked'])} "
                     f"{_plural(recheck['not_asked'], 'row')} after them show a dash.")
        notes.append(text)
    notes_html = "".join(f"<p class='note'>{n}</p>" for n in notes)
    key = ""
    if {"type_1", "type_2"} <= set(alerts.columns):
        key = ("<div class='keyline'><span>Object type:</span>"
               + "".join(f"<span>{_type_glyph(t)}{TYPE_NAME[t]}</span>" for t in TYPE_ORDER)
               + "<span class='k-id'>Small number: NORAD catalogue ID</span></div>")
    return intro + notes_html + key + top_conjunctions_table(alerts, top, A, recheck)


# ---- private CDM section ------------------------------------------------------- #
def _cdm_section(summary: dict, matches: pd.DataFrame, misses: pd.DataFrame, number: int = 2) -> str:
    """Comparison with official CDMs. CDMs are not basic SSA data under the
    Space-Track sharing policy, so this section is only built with --with-cdm
    and the resulting page must not be published."""
    recall = summary["recall"]
    residual = summary["miss_distance_residual_km"]
    tca_res = summary["tca_residual_minutes"]

    val_cards = (
        tile("CDMs in scope", str(summary["considered_cdms"]))
        + tile("Matched", str(summary["matched_cdms"]),
               tone="good" if summary["matched_cdms"] else "warn")
        + tile("Recall", f"{recall:.3f}", tone="good" if recall >= 0.9 else "warn")
        + tile(
            "Median miss residual",
            f"{residual['median_abs']:.3f} km" if residual["median_abs"] is not None
            else "n/a",
        )
        + tile(
            "Mean TCA residual",
            f"{tca_res['mean_abs'] * 60:.1f} s" if tca_res["mean_abs"] is not None
            else "n/a",
        )
    )

    miss_note = ""
    if not misses.empty:
        items = "".join(
            f"<li>{_e(m['names'][0])} &times; {_e(m['names'][1])} "
            f"&mdash; CDM {m['cdm_min_range_km']:.3f} km at {m['tca_utc']}</li>"
            for _, m in misses.iterrows()
        )
        miss_note = f"<h3>Missed CDM encounters</h3><ul class='plain'>{items}</ul>"

    return f"""
<section id="cdm">
<h2><span class="n">{number}</span>Validation against official CDMs</h2>
<div class="banner"><b>Private section.</b> CDM data is not covered by the Space-Track approval for
sharing basic data. Do not publish, post or commit this page.</div>
<p class="note">Ground truth is the 18th Space Defense Squadron
<code>cdm_public</code> feed. Our predictions come from public TLEs; theirs come
from high-precision ephemerides and operator data, so exact agreement is not
expected &mdash; the residual columns show how close we get.</p>
<div class="tiles" style="grid-template-columns:repeat(5,minmax(0,1fr))">{val_cards}</div>
{matches_table(matches)}
{miss_note}
<p class="note"><strong>Precision is deliberately not headlined.</strong>
<code>cdm_public</code> exposes only the ~100 most recent public messages, so
the denominator is truncated ground truth rather than a count of false alarms.
Recall &mdash; restricted to CDMs whose objects were both propagated and whose
TCA falls inside the window &mdash; is the defensible metric.</p>
</section>
"""


# --------------------------------------------------------------------------- #
# Page assembly
# --------------------------------------------------------------------------- #
def build_html(
    evidence: dict,
    summary: dict | None,
    matches: pd.DataFrame | None,
    misses: pd.DataFrame | None,
    alerts: pd.DataFrame,
    run: dict | None,
    top: int,
    recheck: dict | None = None,
    source: str | None = None,
    dropped: int = 0,
) -> str:
    generated = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    # Orbital period of the Starlink satellites, from the cached catalogue.
    periods = np.asarray((recheck or {}).get("starlink_period_min") or [], float)
    period_min = float(np.median(periods)) if periods.size >= 100 else None
    A = analyse(alerts, run, period_min, (recheck or {}).get("sma_km"))
    A["source"] = source or "conjunction_alerts.csv"
    # Different-height Starlink pairs at the far end of the miss-distance
    # chart: recompute a sample to see whether they miss by height.
    S = A["shell"]
    A["gap_sample"] = (height_gap_sample(alerts, S["outer_diff_mask"], recheck["catalog"])
                       if S and S["two_kinds"] and S["outer_is_diff"] else None)
    run_ok = run if A["run_matches"] else None

    # section numbers
    order = ["summary", "read", "engine"] + (["cdm"] if summary is not None else []) + ["perf", "findings", "closest", "method"]
    num = {sid: i + 1 for i, sid in enumerate(order)}
    titles = {
        "summary": "Summary", "read": "How to read this", "engine": "Engine evidence",
        "cdm": "CDM validation", "perf": "Performance", "findings": "Findings",
        "closest": "Closest encounters", "method": "Method and limits",
    }
    nav = "".join(f"<li><a href='#{sid}'><span class='n'>{num[sid]}</span>{titles[sid]}</a></li>" for sid in order)

    # figure numbers
    fig_no = {}
    counter = 0
    if run and run.get("stages"):
        counter += 1
        fig_no["stages"] = counter
    for key in ["miss", "speed", "hourly", "close", "types", "altitude", "latitude", "debris"]:
        if key == "types" and not A["types"]:
            continue
        if key == "latitude" and not A["lat"]:
            continue
        if key == "debris" and not A["debris"]:
            continue
        counter += 1
        fig_no[key] = counter
    A["fig_no"] = fig_no

    thr = _num(A["thr"])
    span = _hspan(A["hours"])
    one = A["one_per_pair"]
    window_end = A["t0"] + timedelta(hours=A["hours"])
    run_id = _run_id(run_ok)

    # ---- header ---------------------------------------------------------------
    meta = []
    if run_id:
        meta.append(f"<span>Run <b>{run_id}</b></span>")
    if run_ok:
        meta.append(f"<span>Forecast window <b>{A['t0']:%Y-%m-%d %H:%M}</b> to "
                    f"<b>{window_end:%Y-%m-%d %H:%M} UTC</b> ({span})</span>")
    elif A["span_h"] > 0:
        # No run summary for this file: say what the file itself covers.
        meta.append(f"<span>Closest approaches from <b>{A['tca_min']:%Y-%m-%d %H:%M:%S}</b> to "
                    f"<b>{A['tca_max']:%Y-%m-%d %H:%M:%S} UTC</b> ({_hspan(A['span_h'])})</span>")
    else:
        meta.append(f"<span>Closest approach at <b>{A['tca_min']:%Y-%m-%d %H:%M:%S} UTC</b></span>")
    meta.append(f"<span>Page built <b>{generated}</b></span>")
    meta.append(f"<span class='src'>{SOURCE_LINE}</span>")
    private = ""
    if summary is not None:
        private = ("<div class='banner'><b>Private build.</b> This page was made with <code>--with-cdm</code> and contains "
                   "CDM data, which the Space-Track terms do not allow us to publish. Do not post, share or commit it.</div>")

    # ---- 1 summary ------------------------------------------------------------
    tiles = [
        tile(f"Encounters within {thr} km", _i(A["n"]),
             (f"in a {span} forecast" if run_ok else f"closest approaches over {_hspan(A['span_h'])}" if A["span_h"] > 0 else "in the alert file")
             + (" &middot; each pair once, at its closest pass" if one and A["n"] > 1 else ""), lead=True),
        tile("Under 1 km", _i(A["lt1"]), f"{_pct(A['lt1'], A['n'])} of all &middot; {_i(A['lt100m'])} under 100 m"),
        tile("Closest predicted pass", _miss(A["closest_km"]),
             f"{_e(A['closest_pair'][0])} × {_e(A['closest_pair'][1])}"),
    ]
    if run_ok:
        tiles.append(tile("Objects screened", _i(run_ok.get("objects", 0)),
                          f"{_i(A['objects_involved'])} of them in at least one encounter"))
        sv = float(run_ok.get("state_vectors", 0))
        tiles.append(tile("State vectors computed", f"{sv / 1e6:,.1f}<small>million</small>" if sv >= 1e6 else _i(sv),
                          f"{_i(run_ok.get('objects', 0))} objects × {_i(run_ok.get('time_steps', 0))} time steps"
                          if run_ok.get("objects", 0) * run_ok.get("time_steps", 0) == sv else ""))
        tiles.append(tile("Run time", _dur(run_ok.get("wall_clock_seconds", 0)),
                          f"{run_ok.get('wall_clock_seconds', 0):,.1f} s on {run_ok.get('workers', 1)} "
                          f"worker {_plural(run_ok.get('workers', 1), 'process', 'processes')}"))
    else:
        tiles.append(tile("Objects involved", _i(A["objects_involved"]), "in at least one encounter"))
        tiles.append(tile("Median closing speed", f"{A['speed']['median']:.1f}<small>km/s</small>",
                          f"fastest {A['speed']['max']:.1f} km/s"))

    band_total = sum(c for _, _, c in A["bands"])
    seg = "<div class='seg' role='img' aria-label='Encounters by miss-distance band'>"
    for cls, label, count in A["bands"]:
        if count <= 0:
            continue
        share = count / band_total
        text = f"{share * 100:.1f}%"
        fits = share * 760 >= len(text) * 7.6 + 18
        seg += (f"<div class='{cls}{'' if fits else ' nolabel'}' style='flex:{share:.5f} 1 0' "
                f"title='{label}: {_i(count)} ({text})'>{text if fits else ''}</div>")
    seg += "</div>"
    seg_legend = _legend([(cls, f"{label}: {_i(count)}") for cls, label, count in A["bands"]])

    findings = []
    M = A["miss"]
    if not M["testable"]:
        findings.append(
            f"<b>{_i(A['n'])} {_plural(A['n'], 'encounter')}</b> is too few to test the spread of miss distances against random crossings "
            f"(<a href='#fig-miss'>figure {fig_no['miss']}</a>)."
        )
        if A["split"]:
            findings.append(
                f"<b>Starlink × Starlink is {_pct(A['n_ss'], A['n'])} of the encounters</b> and {_pct(A['lt1_ss'], A['lt1'])} of those under 1 km."
                if A["lt1"] else f"<b>Starlink × Starlink is {_pct(A['n_ss'], A['n'])} of the encounters.</b>"
            )
    elif A["split"]:
        findings.append(
            f"<b>Miss distances stay close to what random crossings give.</b> For pairs other than Starlink × Starlink, the number of encounters in each "
            f"{_num(M['w'])} km ring of miss distance is within {M['dev'] * 100:.1f}% of the random-crossing count "
            f"(<a href='#fig-miss'>figure {fig_no['miss']}</a>)."
            if M["dev"] <= 0.20 else
            f"<b>Other pairs depart from random crossings</b> by up to {M['dev'] * 100:.1f}% in a {_num(M['w'])} km ring "
            f"(<a href='#fig-miss'>figure {fig_no['miss']}</a>)."
        )
        findings.append(
            f"<b>Starlink × Starlink is {_pct(A['n_ss'], A['n'])} of the encounters"
            + (f" and {_pct(A['lt1_ss'], A['lt1'])} of those under 1 km" if A["lt1"] else "") + ".</b> "
            + (f"These pairs do not behave like random crossings (in one {_num(M['w'])} km ring of miss distance they are {_times(M['ss_dev_ratio'])} the random-crossing count), "
               "so every chart on this page shows them separately."
               if M["ss_testable"] and M["ss_dev"] > 0.20 else
               "Every chart on this page shows these pairs separately.")
        )
        C = A["close"]
        if C["ss_growth"] and C["ss_growth"] >= 2 and C["ss_ends"][1] >= 100:
            same_note = (f" {_pct(S['lt1_same'], S['lt1'])} of the Starlink × Starlink pairs under 1 km are two satellites at the same height."
                         if S and S["two_kinds"] and S["inner_is_same"] else "")
            findings.append(
                f"<b>Their close passes come late in the forecast</b>: {_i(C['ss_ends'][0])} under 1 km in the first {_hspan(C['span'])}, "
                f"{_i(C['ss_ends'][1])} in the last {_hspan(C['span'])}, while other pairs "
                f"{'stay level' if C['oth_steady'] else 'go'} "
                f"({_i(C['oth_ends'][0])} and {_i(C['oth_ends'][1])}).{same_note}"
                + (" A likely cause is the forecast, which knows no station-keeping, not the traffic." if C["oth_steady"] else "")
                + (" Each pair is counted once, at its closest pass, so this is where closest passes fall, not a count of all passes"
                   if one else " See")
                + f" (<a href='#fig-close'>figure {fig_no['close']}</a>)."
            )
    else:
        findings.append(
            f"<b>Miss distances against random crossings:</b> every {_num(M['w'])} km ring is within {M['dev'] * 100:.1f}% of the "
            f"random-crossing count (<a href='#fig-miss'>figure {fig_no['miss']}</a>)."
        )
    Al = A["alt"]
    findings.append(
        f"<b>{_pct(Al['in_band'], A['n'])} of all encounters happen between {_i(Al['band'][0])} and {_i(Al['band'][1])} km altitude</b> "
        f"(<a href='#fig-altitude'>figure {fig_no['altitude']}</a>)."
    )
    if run_ok and run_ok.get("stages"):
        top_stage = max(run_ok["stages"], key=lambda s: s["seconds"])
        findings.append(
            f"<b>The run took {_dur(run_ok['wall_clock_seconds'])}</b> for {_i(run_ok['state_vectors'])} state vectors; "
            f"{top_stage['seconds'] / run_ok['wall_clock_seconds'] * 100:.1f}% of that is propagation and screening "
            f"(<a href='#fig-stages'>figure {fig_no['stages']}</a>)."
            if top_stage["stage"] in ("parallel_screen", "propagation", "spatial_search") else
            f"<b>The run took {_dur(run_ok['wall_clock_seconds'])}</b> for {_i(run_ok['state_vectors'])} state vectors "
            f"(<a href='#fig-stages'>figure {fig_no['stages']}</a>)."
        )
    if recheck and recheck["judged"]:
        ok, judged = recheck["consistent"], recheck["judged"]
        lead = ("The closest encounter reproduces." if judged == 1 and ok else
                "The closest encounter does not reproduce." if judged == 1 else
                "The closest encounters reproduce." if ok == judged else
                f"{_i(ok)} of the {_i(judged)} closest encounters reproduce.")
        findings.append(
            f"<b>{lead}</b> Recomputed from the cached catalogue when this page was built, "
            f"{_recheck_phrase(recheck)} (<a href='#closest'>section {num['closest']}</a>)."
        )

    summary_html = f"""
<section id="summary">
<h2><span class="n">{num['summary']}</span>Summary</h2>
<div class="tiles">{''.join(tiles)}</div>
<div class="card">
  <h3>{f"All {_i(A['n'])} encounters" if A['n'] > 1 else "The one encounter"} by miss distance</h3>
  {seg}{seg_legend}
  <p class="note">The three bands and their colours are the ones the 3D console uses. An encounter is a predicted close pass, not a predicted collision.</p>
</div>
<div class="card">
  <h3>What the run shows</h3>
  <ol class="find">{''.join(f'<li>{f}</li>' for f in findings)}</ol>
</div>
</section>"""

    # ---- 2 how to read ----------------------------------------------------------
    defs = [
        ("Encounter", f"Two catalogued objects predicted to come within {thr} km of each other"
                      + (f" during the {span} forecast window. " if run_ok else ". ")
                      + ("Each pair is listed once, at its closest pass in the window. Its other passes are dropped, "
                         "so the page counts pairs, not passes." if one else
                         f"This file has {_i(A['n'])} rows for {_i(A['pairs'])} different pairs of objects.")),
        ("Miss distance", "The smallest predicted distance between the two objects at that pass."),
        ("Closest approach (TCA)", "The moment of that smallest distance, in UTC."),
        ("Closing speed", "How fast the two objects move relative to each other at closest approach."),
        ("Element set, SGP4", "An element set (TLE) is the public description of one object's orbit. SGP4 is the standard model that turns it into a position and velocity at a given time."),
        ("State vector", "One object's position and velocity at one time step. The engine computes one for every object at every step."),
        ("Starlink × Starlink", "An encounter in which both objects' catalogue names begin with STARLINK. Everything else is an “other pair”. "
                                "The charts keep the two apart because they behave differently."),
        ("What a close pass is not", "It is not a collision forecast. Public element sets are less precise than an operator's own tracking, "
                                     "so read a predicted miss of a few metres as “very close on this prediction”, not as a measurement."),
    ]
    read_html = f"""
<section id="read">
<h2><span class="n">{num['read']}</span>How to read this</h2>
<p class="intro">This page answers two questions about one run of the engine: <b>did the code really run</b> (sections {num['engine']} and {num['perf']}),
and <b>what did it find</b> (sections {num['findings']} and {num['closest']}). Every number is read from the run's files when the page is built.
Every sentence that interprets a chart is chosen by a test on those numbers, and each figure has a “show the numbers” table underneath so the claim can be checked.</p>
<dl class="defs">{''.join(f'<div><dt>{k}.</dt> <dd>{v}</dd></div>' for k, v in defs)}</dl>
</section>"""

    # ---- 3 engine evidence --------------------------------------------------------
    engine_cards = (
        tile("Objects propagated", f"{evidence['objects']:,}", f"the first {evidence['objects']:,} usable objects in the cached catalogue")
        + tile("State vectors", f"{evidence['vectors']:,}",
               f"{evidence['objects']:,} objects × {evidence['steps']} one-minute steps")
        + tile("SGP4 rate", f"{evidence['rate']:,.0f}<small>/s</small>",
               f"one process, measured just now: the fastest of {evidence['repeats']} identical calls", tone="good")
        + tile("Array dtype", evidence["dtype"], f"positions {evidence['shape']}")
    )
    full_run = (f"used all {_i(run['objects'])} objects it screened" if run and run.get("objects")
                else "used every object it screened")
    recheck_line = ""
    if recheck and recheck["judged"]:
        recheck_line = (
            f"<p class='note'><b style='color:var(--text)'>Second piece of evidence.</b> The closest encounters in the alert file were recomputed "
            f"in the same build: {_recheck_phrase(recheck)}. "
            f"The recomputed values are in the table in <a href='#closest'>section {num['closest']}</a>.</p>"
        )
    engine_html = f"""
<section id="engine">
<h2><span class="n">{num['engine']}</span>Engine evidence: SGP4 on NumPy arrays</h2>
<p class="intro">Run live when this page was built ({generated}). The transcript below is the actual output of
<code>sgp4.api.SatrecArray.sgp4()</code> called on NumPy float64 arrays: shapes, dtypes and a real state vector,
not a description of what the code intends to do.</p>
<div class="tiles four">{engine_cards}</div>
<pre>{_e(evidence['transcript'])}</pre>
<p class="note">A single <code>sgp4()</code> call returns the <code>[N, T]</code> error matrix and the <code>[N, T, 3]</code>
position and velocity tensors. No Python loop touches an individual object, which is what makes full-catalogue propagation tractable.
This live pass uses {evidence['objects']:,} objects for one hour so the page builds quickly; the full run in section {num['perf']} {full_run}.</p>
{recheck_line}
</section>"""

    cdm_html = _cdm_section(summary, matches, misses, num["cdm"]) if summary is not None else ""

    # ---- performance -----------------------------------------------------------------
    if run:
        mismatch = ""
        if not A["run_matches"]:
            mismatch = (
                f"<div class='banner'><b>Different run.</b> The newest run summary in <code>logs/</code> lists "
                f"{_i(run.get('distinct_encounters', 0))} encounters, but the alert file has {_i(A['n'])}. "
                "The figures in this section describe that run, not necessarily the encounters on the rest of this page.</div>"
            )
        perf_tiles = [
            tile("Wall clock", f"{run.get('wall_clock_seconds', 0):,.1f}<small>s</small>", _dur(run.get("wall_clock_seconds", 0)) + " start to finish"),
            tile("Forecast window", f"{run.get('window_hours', 0):g}<small>h</small>",
                 f"{_i(run.get('time_steps', 0))} steps of {run.get('step_minutes', 0):g} min"),
            tile("Objects", _i(run.get("objects", 0)),
                 f"element sets no older than {run['max_epoch_age_days']:g} days" if run.get("max_epoch_age_days") else ""),
            tile("Throughput", f"{run.get('state_vectors_per_second', 0):,.0f}<small>/s</small>", "state vectors a second, whole run"),
            tile("Worker processes", str(run.get("workers", 1)), "the window is split along time"),
            tile("Resident memory", f"{run.get('resident_memory_mb', 0):,.0f}<small>MB</small>", "main process, at the end of the run"),
        ]
        perf_body = (mismatch + f"<div class='tiles'>{''.join(perf_tiles)}</div>" + funnel(run, A)
                     + (stage_figure(run, fig_no["stages"], private=summary is not None) if run.get("stages") else ""))
    else:
        perf_body = "<p class='note'>No run summary found in <code>logs/</code>, so there is no timing to show.</p>"
    perf_html = f"""
<section id="perf">
<h2><span class="n">{num['perf']}</span>Performance of the full run</h2>
<p class="intro">Read from the run summary the engine wrote when it finished{f" (<code>logs/{_e(run['_file'])}</code>)" if run and run.get('_file') else ''}.</p>
{perf_body}
</section>"""

    # ---- findings ----------------------------------------------------------------------
    figs = [fig_miss(A, fig_no["miss"]),
            fig_speed(A, fig_no["speed"], evidence).replace("{ENGINE_NO}", str(num["engine"])),
            fig_hourly(A, fig_no["hourly"], fig_no["close"], run_ok),
            fig_close(A, fig_no["close"])]
    if A["types"]:
        figs.append(fig_types(A, fig_no["types"]))
    figs.append(fig_altitude(A, fig_no["altitude"]))
    if A["lat"]:
        figs.append(fig_latitude(A, fig_no["latitude"], recheck))
    if A["debris"]:
        figs.append(fig_debris(A, fig_no["debris"]))
    split_note = (
        f" Blue is every pair except Starlink × Starlink ({_i(A['n_oth'])} encounters); amber is Starlink × Starlink ({_i(A['n_ss'])})."
        if A["split"] else ""
    )
    findings_html = f"""
<section id="findings">
<h2><span class="n">{num['findings']}</span>Findings: what the run found</h2>
<p class="intro">{f"All {_i(A['n'])} encounters, not only the closest." if A['n'] > 1 else "The one encounter in the alert file."}{split_note}
<span class="screen-only">Hover a chart for the values, or open the table under it.</span></p>
{''.join(figs)}
</section>"""

    # ---- closest ---------------------------------------------------------------------------
    closest_html = f"""
<section id="closest">
<h2><span class="n">{num['closest']}</span>Closest encounters (smallest miss distances)</h2>
{closest_section(alerts, A, top, recheck, fig_no.get('close'))}
</section>"""

    # ---- method ------------------------------------------------------------------------------
    method = []
    if run_ok:
        method.append(
            f"<b>Catalogue.</b> {_i(run_ok.get('objects', 0))} objects in low Earth orbit"
            + (f" whose element sets were no older than {run_ok['max_epoch_age_days']:g} days" if run_ok.get("max_epoch_age_days") else "")
            + "."
        )
        method.append(
            f"<b>Propagation.</b> SGP4 for every object at every {run_ok.get('step_minutes', 0):g} min step of the {span} window: "
            f"{_i(run_ok.get('time_steps', 0))} steps."
        )
        if run_ok.get("screening_radius_km"):
            method.append(
                f"<b>Screening.</b> At each step a k-d tree finds every pair within {run_ok['screening_radius_km']:g} km, a radius wide enough "
                "that no pass inside the step can be missed. For each such pair the closest approach inside the step is solved, treating the "
                f"relative motion as a straight line, and pairs that come within {thr} km are kept."
            )
        if run_ok.get("min_rel_speed_km_s"):
            method.append(
                f"<b>Left out.</b> Pairs closing slower than {run_ok['min_rel_speed_km_s']:g} km/s: objects flying together, such as docked modules, "
                "rather than objects passing each other."
            )
        if run_ok.get("raw_detections"):
            raw = int(run_ok["raw_detections"])
            if one:
                method.append(
                    f"<b>One row per pair.</b> {_i(raw)} step-level detections are reduced to {_i(A['n'])} rows: for each pair of objects "
                    "only the detection with the smallest miss distance is kept."
                    + (f" The {_i(raw - A['n'])} dropped detections are the same pass seen at another time step, or other, wider passes "
                       "of the same pair. The run does not record how many of each." if raw > A["n"] else "")
                )
            else:
                method.append(f"<b>Detections.</b> {_i(raw)} step-level detections; the alert file has {_i(A['n'])} rows "
                              f"for {_i(A['pairs'])} different pairs.")
    if A["refined"]:
        tol = recheck["tolerance_s"] if recheck else float(inspect.signature(refine_tca).parameters["tolerance_seconds"].default)
        k = A["refined"]
        text = (
            f"<b>Refinement.</b> The {_i(k)} {_plural(k, 'pair')} that {_plural(k, 'was', 'were')} closest on the straight-line estimate "
            f"{_plural(k, 'is', 'are')} searched again with direct SGP4 calls, down to a {tol:g} s bracket around the closest approach. "
            "The search result replaces the estimate whether it comes out closer or wider"
        )
        if k > 1 and A["refined_in_top"] < k:
            text += (f", so these are no longer exactly the {_i(k)} closest rows: {_i(A['refined_in_top'])} of them are among the {_i(k)} "
                     f"smallest listed miss distances, and the widest now sits at {_miss(A['refined_widest_km'])}, rank {_i(A['refined_widest_rank'])}")
        text += "."
        if A["n"] > k:
            text += f" The other {_i(A['n'] - k)} {_plural(A['n'] - k, 'row keeps', 'rows keep')} the straight-line estimate."
        method.append(text)
    limits = []
    if one and A["n"] > 1:
        time_figs = " and ".join(str(fig_no[k]) for k in ("hourly", "close") if k in fig_no)
        limits.append(
            f"<b>Not every pass is listed.</b> A pair that comes within {thr} km more than once in the window is listed once, "
            f"at its closest pass. The counts through time (figures {time_figs}) are therefore counts of pairs, not of passes."
        )
    limits += [
        "<b>No collision probability here.</b> This page ranks by miss distance only. The console's database build adds a probability of collision.",
        "<b>The forecast knows no future manoeuvres.</b> Every object flies on its last published element set for the whole window"
        + (f" (see <a href='#fig-close'>figure {fig_no['close']}</a>)." if A["split"] else "."),
        "<b>Public element sets are approximate.</b> A predicted miss of a few metres means “very close on this prediction”.",
        "<b>The Starlink × Starlink split is by name.</b> A pair counts when both catalogue names begin with STARLINK.",
    ]
    if S and S["two_kinds"]:
        limits.append(
            f"<b>Same height is judged by orbit size.</b> Two Starlink satellites count as at the same height when their semi-major axes, "
            f"worked out from the mean motion in the cached catalogue, are within {_num(SAME_HEIGHT_KM)} km of each other. "
            "It is a mean height over the orbit, not the height at the moment of a pass."
        )
    if recheck:
        age = float(getattr(config, "MAX_EPOCH_AGE_DAYS", 0) or 0)
        limits.append(
            "<b>The cached catalogue is read when the page is built.</b> "
            + (f"An object whose element set is by then more than {age:g} days old is left out, so " if age else "So ")
            + "the counts this page takes from the catalogue (Starlink satellites, orbit sizes, the live re-check) "
            "can change by a few objects with the build date."
        )
    dropped_note = (
        f" {_i(dropped)} more {_plural(dropped, 'row')} of the file had no usable time, miss distance, closing speed, altitude or "
        f"object ID and {_plural(dropped, 'was', 'were')} left out of every count on this page." if dropped else ""
    )
    method_html = f"""
<section id="method">
<h2><span class="n">{num['method']}</span>Method and limits</h2>
<div class="cols2">
  <div><div class="eyebrow">How the run works</div><ul class="plain">{''.join(f'<li>{m}</li>' for m in method) or '<li>No run summary matches this alert file, so the run settings are not known.</li>'}</ul></div>
  <div><div class="eyebrow">What this page does not show</div><ul class="plain">{''.join(f'<li>{m}</li>' for m in limits)}</ul></div>
</div>
<p class="note">To reproduce: <code>python main.py --full</code> runs the engine and writes <code>conjunction_alerts.csv</code> and the run summary;
<code>python report.py --open</code> builds this page from them. Input file for this page: <code>{_e(A.get('source', 'conjunction_alerts.csv'))}</code>,
{_i(A['n'])} {_plural(A['n'], 'row')}, closest approaches from {A['tca_min']:%Y-%m-%d %H:%M:%S} to {A['tca_max']:%Y-%m-%d %H:%M:%S} UTC.{dropped_note}</p>
</section>"""

    hatch = ("<svg width='0' height='0' style='position:absolute' aria-hidden='true'><defs>"
             "<pattern id='hatch-ss' width='5' height='5' patternUnits='userSpaceOnUse' patternTransform='rotate(45)'>"
             "<rect width='5' height='5' style='fill:var(--s4)'/><rect width='1.6' height='5' style='fill:var(--hatch)'/>"
             "</pattern></defs></svg>")

    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Orbital Sentinel &mdash; Evidence report</title>
<style>{CSS}</style></head><body>{hatch}<div class="wrap">

<header class="top">
  <div class="eyebrow">Project Orbital Sentinel</div>
  <h1>Evidence report: the run and what it found</h1>
  <p class="lede">The engine screened the public satellite catalogue for close approaches. This page shows that the code ran,
  how long each part took, and what the {_i(A['n'])} {_plural(A['n'], 'encounter')} it found {_plural(A['n'], 'looks', 'look')} like.</p>
  <div class="meta">{''.join(meta)}</div>
  {private}
</header>

<nav class="toc" aria-label="Sections"><ol>{nav}</ol></nav>
{summary_html}
{read_html}
{engine_html}
{cdm_html}
{perf_html}
{findings_html}
{closest_html}
{method_html}

<footer>
Orbital Sentinel &middot; vectorized SGP4 propagation, cKDTree spatial screening. Page built {generated} by <code>report.py</code>.<br>
<span class="src">{SOURCE_LINE}.</span>
</footer>

</div><script>{JS}</script></body></html>"""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="report",
        description="Generate an evidence report for the pipeline results.",
    )
    parser.add_argument("--input", default="conjunction_alerts.csv")
    parser.add_argument("--output", default="results.html")
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument(
        "--evidence-objects", type=int, default=2000,
        help="Objects used for the live SGP4 demonstration (default: 2000).",
    )
    parser.add_argument(
        "--with-cdm", action="store_true",
        help="Add the comparison with official CDMs. CDMs are not covered by the "
             "Space-Track blanket sharing approval, so do not publish that page.",
    )
    parser.add_argument("--open", action="store_true")
    args = parser.parse_args(argv)
    if args.top < 0:
        parser.error("--top must be 0 or more (0 leaves the closest-encounter table out)")
    return args


REQUIRED_COLUMNS = [
    "tca_utc", "norad_1", "norad_2", "name_1", "name_2",
    "miss_distance_km", "relative_speed_km_s", "altitude_km",
]


def clean_alerts(alerts: pd.DataFrame, source: Path) -> tuple[pd.DataFrame, int]:
    """Check the alert file has what the page needs and drop unusable rows.

    Returns the usable rows and how many were dropped, so the page can say so.
    """
    missing = [c for c in REQUIRED_COLUMNS if c not in alerts.columns]
    if missing:
        raise SystemExit(
            f"{source} is missing the column{'s' if len(missing) > 1 else ''} {', '.join(missing)}. "
            "The report needs: " + ", ".join(REQUIRED_COLUMNS) + "."
        )
    alerts = alerts.copy()
    numeric = ["norad_1", "norad_2", "miss_distance_km", "relative_speed_km_s", "altitude_km"]
    for column in numeric:
        alerts[column] = pd.to_numeric(alerts[column], errors="coerce")
    stamps = pd.to_datetime(alerts["tca_utc"], errors="coerce")
    values = alerts[numeric].to_numpy(float)
    bad = stamps.isna().to_numpy() | ~np.isfinite(values).all(axis=1) | (alerts["miss_distance_km"].to_numpy(float) < 0)
    dropped = int(bad.sum())
    if dropped:
        log.warning("%d of %d rows in %s have no usable time, distance, speed, altitude or ID; left out.",
                    dropped, len(alerts), source)
        alerts = alerts.loc[~bad].reset_index(drop=True)
    if alerts.empty:
        raise SystemExit(f"{source} has no usable rows to report on.")
    alerts["norad_1"] = alerts["norad_1"].astype(np.int64)
    alerts["norad_2"] = alerts["norad_2"].astype(np.int64)
    return alerts, dropped


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    source = Path(args.input)
    if not source.exists():
        raise SystemExit(
            f"No alert file at {source}. Run the pipeline first: "
            "python main.py --full"
        )

    try:
        alerts = pd.read_csv(source)
    except pd.errors.EmptyDataError:
        raise SystemExit(f"{source} is empty: it has no header and no rows to report on.") from None
    except (pd.errors.ParserError, UnicodeDecodeError) as exc:
        raise SystemExit(f"{source} could not be read as a CSV file: {exc}") from None
    if alerts.empty:
        raise SystemExit(f"{source} has no rows to report on.")
    alerts, dropped = clean_alerts(alerts, source)

    log.info("Running live SGP4 evidence pass.")
    evidence = engine_evidence(n_objects=args.evidence_objects)

    log.info("Re-checking the closest encounters against the cached catalogue.")
    recheck = live_recheck(alerts.nsmallest(args.top, "miss_distance_km"))

    summary = matches = misses = None
    if args.with_cdm:
        log.info("Recomputing CDM validation.")
        summary, matches, misses = cdm_validation(alerts)

    run = latest_run_summary()
    page = build_html(evidence, summary, matches, misses, alerts, run, args.top, recheck,
                      source=source.name, dropped=dropped)

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(page, encoding="utf-8")
    log.info("Wrote %s (%.0f KB)", output, output.stat().st_size / 1024)
    if summary is not None:
        log.info("CDM recall %.3f on %d CDMs", summary["recall"], summary["considered_cdms"])

    if args.open:
        import webbrowser

        webbrowser.open(output.resolve().as_uri())
    return 0


if __name__ == "__main__":
    sys.exit(main())
