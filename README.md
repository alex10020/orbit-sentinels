# Project Orbital Sentinel

A vectorized orbital propagation and 3D spatial-indexing engine that forecasts
LEO satellite and debris conjunctions over a rolling 72-hour window.

Orbital data: U.S. Space Command, via Space-Track.org.

## Assessment 2 results · 9 December 2026

The engine screened **28,810 objects** over 72 hours in **179 seconds** on 12 worker processes.
Of the 32,321 objects in low Earth orbit, the screen included those with orbital periods
under 225 minutes and element sets no more than 14 days old.

| Measure | December run |
|---|---:|
| One-minute time steps | 4,320 |
| Positions computed | 124,459,200 |
| Encounters within 5 km | 160,862 |
| Encounters under 1 km | 13,592 |

The [PostgreSQL v2 pipeline](pipeline/README.md) links each run to its catalog snapshot.
MongoDB preserves the source records. The report uses the 9 December run for analysis
and a separate 11 December run for selected console demonstrations.

## Engine design

The design target is throughput. Two bottlenecks decide whether a full-catalog
screen is feasible in Python, and both are pushed out of the interpreter:

| Bottleneck | Naive approach | What this engine does |
|---|---|---|
| **Physics** | Loop `Satrec.sgp4()` per object, per time step | One `SatrecArray.sgp4()` call propagates all *N* objects across all *T* timestamps inside compiled C++ |
| **Search** | O(N²) all-pairs distance (~400M comparisons *per time step* at N=28,000) | O(N log N) `scipy.spatial.cKDTree.query_pairs()` returns only pairs already inside the screening radius |

A third problem is less obvious than either of those, and it is the one that
actually decides whether the output is worth anything. See
[Two-stage screening](#two-stage-screening-the-bug-that-matters-most).

---

## Historical benchmark · September 2026

72-hour forecast, 1-minute steps, 5 km screening threshold, whole LEO catalog,
across 22 CPU cores. These numbers come from a run in September 2026, with the
72-hour window starting on 15 September. The counts change with every catalog
snapshot, so later runs give different numbers.

| | |
|---|---|
| Objects propagated | 28,298 |
| Time steps | 4,320 |
| State vectors computed | **122,247,360** |
| Wall clock | **98.5 s** (6.1x faster than single-process 602 s) |
| Screening throughput | 1.42M state vectors/sec across 22 cores |
| End-to-end rate | 1.24M state vectors/sec |
| Brute-force comparisons avoided | ~1.73 x 10^12 |
| Resident memory | 352 MB (parent), flat across the run |
| Distinct encounters within 5 km | 184,624 |

### Highest-risk encounters

The top of the risk table is populated by exactly the objects operational SSA
cares about -- Starlink shell crossings, and debris from the CZ-6A upper-stage
breakups:

```
TCA (UTC)             OBJECT 1                   OBJECT 2               MISS km  REL km/s   ALT km
2026-09-17 13:09:51   58744 STARLINK-31167       67996 STARLINK-36979     0.008     2.292      479
2026-09-17 04:14:47   46457 JILIN-01 GAOFEN 3E   54352 CZ-6A DEB          0.011    14.044      347
2026-09-18 13:59:29   54841 STARLINK-4659        63399 STARLINK-33531     0.016     2.330      487
2026-09-18 01:45:39   57716 STARLINK-30281       58121 STARLINK-30799     0.019     1.279      488
```

### Reading these numbers honestly

**184,624 encounters over 72 hours is physically correct, not a bug.** The
kinetic-theory estimate for a 5 km cross-section across 28,298 objects in the
LEO shell predicts ~10^5 events over this window -- the same order. The lesson
is that **5 km is a screening volume, not an alert threshold.** Operational SSA
ranks candidates by probability of collision, not by raw miss distance. The
ranked table is the actionable output; the full list is the screen that feeds it.

---

## Quick start

```bash
python -m venv venv
venv\Scripts\activate          # Windows;  source venv/bin/activate on POSIX
pip install -r requirements.txt

cp .env.example .env           # then fill in your Space-Track credentials

python main.py                 # 10-minute smoke test, first 1,000 objects
python main.py --full          # full 72-hour forecast over the LEO catalog
python console.py --open       # interactive 3D console   -> console.html
python visualize.py --open     # static 3D encounter map  -> index.html
python simulate.py --open      # animated orbital playback -> simulation.html
python report.py --open        # engine evidence & results -> results.html
python test_sentinel.py        # 37 correctness tests, no pytest required
```

### Useful invocations

```bash
python main.py --hours 6 --max-objects 5000     # medium run
python main.py --full --refresh                 # force a fresh catalog download
python main.py --full --threshold 10            # widen the screening radius
python main.py --full --no-refine --no-validate # fastest possible screen
python main.py --full --workers 8               # cap the process pool
python main.py --full --no-parallel             # single-process path
python main.py --full --step 0.5                # faster AND more accurate
```

Run `python main.py --help` for the full flag list.

---

## Architecture

```
orbit-sentinels/
├── config.py          Constants, .env loading, tunable thresholds
├── ingestion.py       Space-Track auth, rate-limited fetch, caching, TLE parsing
├── propagation.py     SatrecArray vectorized SGP4 + sub-second TCA refinement
├── spatial_index.py   cKDTree construction and two-stage conjunction query
├── parallel.py        Multiprocessing pool over independent time chunks
├── validator.py       Accuracy benchmarking of the screen
├── logger.py          Profiling, alert tables, pandas/JSON/CSV output
├── main.py            Pipeline orchestrator and CLI
├── console.py         Interactive 3D console (globe, playback, avoidance) -> console.html
├── web/               Console page, its JS, the avoidance planner and vendored libraries
├── visualize.py       Plotly 3D globe of encounters -> index.html
├── simulate.py        Animated orbital playback -> simulation.html
├── report.py          Evidence + validation dashboard -> results.html
├── test_sentinel.py   Correctness tests
└── pipeline/          Ingestion into PostgreSQL, MongoDB raw store, daily job (see pipeline/README.md)
```

Data flows `Ingestion -> SatrecArray -> cKDTree -> Conjunction Log -> Metrics`.

### Outputs

The headline artifact is **`conjunction_alerts.csv`** in the project root: the
final, filtered, deduplicated alert table written via pandas, sorted closest
approach first. It carries the TEME Cartesian position (`x_km`, `y_km`, `z_km`)
of each encounter so `visualize.py` can plot it without re-running the
propagator. Everything else lands in `logs/` (gitignored):

- `conjunctions_<run>.csv` / `.json` — the same events, timestamped per run
- `run_summary_<run>.json` — throughput, per-stage profile, validation metrics
- `sentinel_<run>.log` — full run transcript

`visualize.py` reads the alert CSV and writes a standalone **`index.html`**:
Earth as a shaded globe with a wireframe graticule, every conjunction plotted
at its true 3D position, coloured by miss distance, with hover labels naming
both objects. Plotly is inlined, so the page works offline with no server.

Because a full screen yields ~184,000 encounters and a browser will not enjoy
all of them at once, the default plots the closest 15,000 (`--limit 0` for
everything).

The engine itself writes files only. The catalog, the boxscore, the CDMs and
the alerts are then loaded into PostgreSQL by the ingestion pipeline in
[`pipeline/`](pipeline/README.md), which also exports the database for SQL
Server (SSMS) and as CSV. The SQLite pipeline of Assessment 1 is still there as
version 1.

The catalog is cached to `data/latest_catalog.json` and reused for
`CATALOG_MAX_AGE_HOURS` (default 8), so repeated runs do not re-hit the API.
If a download fails, the engine falls back to a stale cache rather than dying.

---

## Two-stage screening: the bug that matters most

Querying the KDTree directly at the 5 km miss-distance threshold **does not
work on a 1-minute grid, and it fails silently.**

Two objects closing at 14 km/s travel 840 km between samples. The nearest grid
sample to their true closest approach can therefore be hundreds of km away from
it, and a 5 km query sees nothing at all. Working the arithmetic backwards, a
naive query on a 1-minute grid can only ever detect encounters slower than
about **0.17 km/s** — which excludes essentially every dangerous debris
conjunction, since those are exactly the high-relative-velocity ones.

This was not theoretical. The first full run of this engine produced 5,282
"conjunctions" but missed encounters listed in the official CDM feed, whose
TLE-derived separations were 0.1-3.7 km, all well inside the threshold. The screen was blind to them purely because of grid sampling.

The fix is the standard SSA screening-volume approach, in two stages:

1. **Coarse pass.** Query the tree at a radius large enough to bracket any
   encounter reachable within one step: `R = threshold + v_max · dt/2`, which
   is **575 km** for a 1-minute step and a 19 km/s maximum closing speed. Any
   pair that conjuncts during the step must appear in this result, as long as
   it closes slower than that assumed maximum. The first runs assumed 16 km/s
   (485 km); the 31 Oct 2026 run then found two encounters at up to 16.54 km/s,
   so the default is now 19 km/s, below the database's physical limit of 22 km/s.
2. **Fine pass.** For each candidate, solve for the closest approach assuming
   linear relative motion across the step. For relative position `Δr` and
   relative velocity `Δv`, the minimising offset is `t* = −(Δr·Δv)/|Δv|²`,
   clamped to the half-step that this sample owns — so consecutive steps tile
   the timeline without gaps or double-counting. Keep only pairs whose miss
   distance at `t*` is within the threshold.

Stage 2 is closed-form and fully vectorized in NumPy, which is what makes this
affordable: it reduces ~308,000 candidate pairs per step to a handful, with no
Python-level loop and no extra SGP4 calls.

**Result: the two-stage screen now recovers the fast-closing encounters that the single-stage query missed entirely.**

The surviving TCA estimates are already sub-step accurate. `refine_tca()` then
polishes the closest encounters against true SGP4 geometry (below).

---

## Seeing the results

Four HTML pages. All are generated locally, are a single standalone file, and
open straight in a browser with no server and no network.

| Command | Output | What it shows |
|---|---|---|
| `python console.py --open` | `console.html` | **The interactive console.** Globe, playback, conjunctions and avoidance in one 3D interface |
| `python report.py --open` | `results.html` | The numbers and the proof behind them |
| `python visualize.py --open` | `index.html` | *Where* conjunctions happen &mdash; static 3D map |
| `python simulate.py --open` | `simulation.html` | *How* they happen &mdash; animated orbits, play/pause |

### `console.html` &mdash; the Sentinel Console

One interactive 3D interface for the whole forecast, built for this project
rather than on a GIS stack (three.js and satellite.js are inlined, nothing
else is needed):

- **Globe and playback.** The whole screened catalog (~30,000 objects) moves
  on a rotating, sunlit Earth from real time up to an hour per second, across
  the full forecast window. Layers toggle payloads, rocket bodies and debris.
- **Conjunctions.** Each encounter flashes at its TCA, coloured by miss
  distance. A timeline of encounter density can be scrubbed, and a linked
  table can be filtered by miss distance, debris, speed and name. Clicking an
  encounter (in the table or on the globe) flies the camera to it, draws both
  orbits, plots range against time and pauses at closest approach.
- **Avoidance maneuver planner** (`web/avoidance.js`). For the selected
  encounter it finds the cheapest single impulsive burn that lifts the miss
  distance to a target (0.5–5 km). It searches the six RTN directions at lead
  times of ½, 1, 2 and 4 orbits. The plan shows as a table (earlier burns cost
  less), a post-burn track in 3D, a post-burn range curve, and an
  encounter-plane chart. Direction, lead time and Δv can also be set by hand.
  It defaults to maneuvering the payload, and says so when neither object can
  maneuver.

**How it stays fast and correct.** The page does not hold precomputed frames.
It gets the element sets and propagates them in the browser with
[satellite.js](https://github.com/shashwatak/satellite-js), a port of the same
Vallado SGP4 code that python-sgp4 wraps, inside a Web Worker. The GPU
extrapolates each object between worker updates. On load, the page
re-propagates a sample of objects that `console.py` embedded python-sgp4
positions for, and the header shows the worst disagreement (typically under a
metre). The conjunctions are not recomputed: they come from
`conjunction_alerts.csv` exactly as `main.py` wrote them.

**How the avoidance planner works.** It takes the maneuvering object's SGP4
state at the burn, adds the Δv, and integrates the burned and unburned states
side by side (two-body + J2, RK4, 5 s steps). The difference between them is
the burn's displacement, which is added to the SGP4 track, so force-model
error largely cancels. The search uses the burn's linear response. Every
recommended burn is then checked with a full nonlinear integration and an
exact-SGP4 closest-approach search. The tests in `web/avoidance.test.js`
compare the integrator with the Clohessy-Wiltshire solution and the
closest-approach search with brute force. *Limits:* single impulsive burns
only. The post-burn track is not re-screened against the rest of the catalog,
and the planner works on miss distance, not probability of collision. The
page labels it illustrative. The separate Pc estimate (`pipeline/README.md`) has to assume a
position error, since public element sets carry no covariance.

```bash
python console.py --open                        # latest run, closest 25,000 encounters
python console.py --limit 0 --output docs/console.html
```

`--limit` caps the encounters embedded in the page (closest first). The page
also embeds every screened object's element set, about 7 MB for a full LEO
catalog.

**Building from the database.** `--from-db` builds the page from PostgreSQL
(see `pipeline/README.md`) instead of the local CSV. It pins the page to one
engine run and to the catalog snapshot that run screened, so a page never
mixes a run with a newer catalog:

```bash
python console.py --from-db --open                          # latest run in the database
python console.py --from-db --run 20261209T170441Z --output console.html
```

A database build adds:

- **Dashboard** (button or `D`, code in `web/dashboard.js`): a forecast
  explorer to December 2028 (objects in LEO, close approaches the engine
  flags, collision risk) under four trend models, for any object group, with
  each model's backtest error; objects per group in December 2028;
  encounters and objects per 25 km altitude shell; the collision-probability
  summary; the avoidance-layer results; and every check in
  `pipeline/pg/03_validation.sql` with its status.
- **Pc per encounter** in the encounter panel (from `pipeline/pg/pc.py`).
- **Colour by owner**: the three largest owners and "Other", in colours that
  stay distinct under the common colour-vision deficiencies.

Every build also draws country borders and names, a 15° graticule with the
equator and prime meridian highlighted, and the rotation axis with N and S
labels. A country's name shows when the country is big enough on screen for
it and no larger neighbour's name is in the way, so more names appear as you
zoom in (Layers → Country names).

**Avoidance layer (boids).** The "Avoidance layer" toggle runs the boids model
of `analysis/boids` live, in its own worker (`web/boids.js`, the same rules as
the Python version). Near-circular objects become agents on the sphere of
their 25 km shell, started from their SGP4 state at the clock. Payloads steer
around predicted close approaches; debris and rocket bodies cannot. Payloads
that are steering light up, and the header counts close passes and
manoeuvres since the layer started. It is a behavioural what-if, not flight
dynamics. One step takes about 100 ms for 24,000 agents, so the layer keeps up
to about 60× real time; faster, it restarts from SGP4 every 15 simulated
minutes.

**Camera culling.** The worker runs SGP4 only for objects the camera can see.
The sky is cut into 288 tiles (15° in right ascension and declination, in the
inertial frame); each update the page sends the tiles in view, widened by how
far an object moves before the next update. The worker places an object
without propagating it by rotating its last SGP4 position in its orbit plane
at the mean motion, and fully re-propagates every object at least every 30
simulated minutes. Eccentric orbits (e > 0.05) are always propagated. The
header shows how many objects were propagated; "Show sky tiles" draws the
tiles in view. With the whole Earth in view most tiles are visible, so the
saving comes when zoomed in (about 9,000 of 28,800 objects around one
encounter).

### `results.html` &mdash; the evidence report

Written to answer "how do I know it actually ran SGP4 and NumPy?" It has three
sections in its public form:

1. **Engine evidence.** Runs a live vectorized propagation when the page is
   generated and prints the real `SatrecArray.sgp4()` output: array shapes,
   `float64` dtypes, a sample TEME state vector with its altitude and speed
   sanity-checked against circular LEO, and the measured throughput. It is a
   transcript, not a description.
2. **Pipeline performance.** Per-stage profile from the most recent run.
3. **Highest-risk conjunctions.** The ranked alert table.

`python report.py --with-cdm` adds a fourth section that compares our
encounters with the official CDMs. CDMs are not covered by Space-Track's
blanket approval for sharing basic SSA data, so that version is for private
use only and is not committed here.

### `simulation.html` &mdash; animated playback

Objects move along their orbits frame by frame with Play/Pause and a scrub
slider; conjunctions ignite in red as they occur, hoverable for the object
names. Every frame is precomputed by the same vectorized SGP4 engine, so the
browser only replays positions and does no orbital mechanics itself.

It defaults to a wider 25 km screening radius than the operational 5 km, so
that events actually appear within a single orbit; `--threshold 5` gives the
real thing, with far fewer flashes.

```bash
python simulate.py --objects 2000 --minutes 95 --frames 200 --open
python simulate.py --threshold 5 --open        # operational threshold
```

Keep the object and frame counts moderate: the page holds
`objects x frames x 3` floats, and a browser will struggle long before the
physics does.

### Where the raw numbers live

Nothing is hidden in the HTML. Everything comes from files you can open:

- `conjunction_alerts.csv` &mdash; every alert, with TEME `x_km/y_km/z_km`
- `logs/run_summary_<run>.json` &mdash; throughput, stage profile, metrics
- `logs/validation_<run>.json` &mdash; the validation metrics in full
- `logs/sentinel_<run>.log` &mdash; the complete run transcript

The console bundles [three.js](https://threejs.org) r149 and satellite.js 5.0.0
(both MIT) and Natural Earth 1:110m land and country outlines via
[world-atlas](https://github.com/topojson/world-atlas) (public domain, packaged
under ISC) in `web/vendor/`.

### 2028 forecast and the avoidance layer

`analysis/forecast_2028.py` rebuilds the LEO population month by month from one
catalog snapshot and extends it to December 2028 with four trend models, each
fitted per object group on the last 36 months and started from today's count:
linear (net additions continue), exponential (the growth rate continues),
quadratic (additions keep accelerating) and damped (Holt's damped trend:
growth carries on but fades). A backtest refits every model on the 36 months
to November 2025 and scores its 12-month forecast against the catalogue.

Close approaches between two groups scale with the product of their sizes
(density squared), calibrated on that snapshot's engine run. The same scaling
carries the summed collision probability (Pc from `pipeline/pg/pc.py`), so the
detection rate and the collision risk are forecast month by month for every
model. Usage is in the script's docstring.

| 9 Dec 2026 snapshot | today | linear | exponential | quadratic | damped |
|---|---|---|---|---|---|
| objects in LEO, Dec 2028 | 31,205 | 36,562 | 41,654 | 42,234 | 33,353 |
| close approaches < 1 km per day, Dec 2028 | 4,531 | 8,123 | 12,075 | 10,889 | 4,830 |
| collision risk, Dec 2028 (today = 100) | 100 | 184 | 274 | 250 | 108 |
| backtest: mean error over 12 months | | 3.2% | 0.7% | 1.8% | 0.7% |

The risk is an index because its level depends on the assumed 1 km position
error. Taken literally, today's summed Pc (0.17 a day) would mean about 62
collisions a year, far more than are observed; Starlink × Starlink pairs carry
75% of it. The damped model stays nearly flat for Starlink because the
catalogued Starlink count barely moved in the last three months (+60, +59,
−32); the data alone cannot say whether that is a pause, more deorbits, or
recent launches not catalogued yet.

`analysis/boids/run_boids.py` runs the avoidance layer as a batch: every
near-circular object (24,333 today) as an agent on its 25 km shell, 4 simulated
hours per scenario, steering off and on, for today and the two 2028
populations. `web/boids.js` is the same model for the console;
`node web/boids.test.js` checks that it reproduces the Python run
(`analysis/boids/fixture_small.json`).

```bash
python analysis/boids/run_boids.py              # -> analysis/output/boids_20261209/
node web/boids.test.js
```

| per day | today | 2028 linear | 2028 exponential |
|---|---|---|---|
| close passes < 1 km, steering off → on | 44,562 → 4,278 | 101,772 → 7,800 | 164,322 → 12,498 |
| manoeuvres | 227,646 | 449,256 | 691,062 |
| unavoidable passes (one side cannot steer) | 3,036 | 2,844 | 2,712 |

Read the ratios, not the counts. Without steering, the 2D shells give 11.4×
the engine's 3D rate for the same objects, because flattening a shell merges
Starlink sub-shells a few km apart that never meet in 3D. Most of the
unavoidable passes are debris against debris. The steering effort the model
reports (about 18 m/s per manoeuvre) is kinematic, not a burn plan.

---

## Physical filtering — why the raw output is wrong without it

An unfiltered 5 km screen over the catalog is dominated by results that are not
conjunctions at all. Three filters make the output meaningful; each is
configurable and each was added in response to a specific false-positive class
observed in real runs.

**1. Relative-velocity gate (`--min-rel-speed`, default 0.05 km/s).**
The single most important filter. Docked station modules, co-deployed payloads
and duplicate element sets sit permanently within metres of each other. Without
this gate the top of the table is ISS (ZVEZDA) vs ISS (DESTINY), CSS (TIANHE-1)
vs CSS (WENTIAN), and similar — reported at 0.000 km miss distance and
0.000 km/s relative speed, because they are the same physical structure. A
genuine LEO conjunction between independent objects closes at hundreds of m/s
to ~16.5 km/s. On a one-hour full-catalog run this filter alone collapsed 4,731
raw detections into 54 real ones.

**2. Epoch-age gate (`--max-epoch-age`, default 14 days).**
About 8.8% of the catalog carries element sets that are years stale. Deep-space
probes are the dangerous case: PSYCHE, LUCY and EUROPA CLIPPER all still list a
`DECAY_DATE` of null under their original launch-phase TLE (epoch age 700–1,800
days, perigee ~160 km). SGP4 will happily propagate those into a dense,
entirely fictitious LEO trajectory that collides with everything. SGP4 accuracy
also degrades quickly past epoch in general, so this doubles as the veracity
control.

**3. Deep-space exclusion (`--include-deep-space` to disable).**
Uses SGP4's own classification (`satrec.method == 'd'`, orbital period ≥ 225
minutes) to drop GEO, Molniya and lunar-transfer objects, which are outside the
LEO screening regime.

A note on the LEO filter: objects are admitted on **perigee**, not apogee, so
highly eccentric objects that dip through the LEO shell are correctly retained
even when their apogee is far above the 2,000 km ceiling.

---

## Time of Closest Approach refinement

The linear-motion solve in stage 2 of the screen is an approximation: it
ignores orbital curvature across the step. After deduplication, the closest
encounters are re-examined with a golden-section search on the true SGP4
separation function, which is smooth and unimodal within a single encounter.

This resolves the TCA to **0.05 s**. Because it evaluates real SGP4 geometry
rather than a linear extrapolation, its answer supersedes the estimate whether
it comes out tighter *or* looser — accepting it only when it improved the
number would bias every reported miss distance downward. Disable with
`--no-refine`.

---

## Parallel execution

Time chunks are independent -- each needs nothing from its neighbours and
produces its own event list -- so the screen fans out across cores with
`multiprocessing.Pool`. Measured on the full 72-hour window, 22 cores:

| | Wall clock |
|---|---|
| Single process (`--no-parallel`) | 602 s |
| 22 worker processes (default) | **98.5 s** |
| | **6.1x** |

Both paths produce **byte-identical** event lists; a test asserts this rather
than trusting it.

Three details were not optional:

**`Satrec` objects cannot be pickled.** The parent cannot ship a built
`SatrecArray` to a worker. Each worker instead receives the raw TLE text once
through the pool initializer and builds its own `SatrecArray` in its own
address space -- paid once per worker, not once per chunk.

**Chunk size needs a floor as well as a ceiling.** Memory bounds a chunk from
above (~120 steps), but sizing by memory alone gave a 30-step window a single
chunk, so one worker did everything while 21 idled. Sizing by worker count
alone was worse: it drove chunks down to *one step each*, which throws away the
vectorization the whole engine is built on and leaves only pickling overhead --
measured at zero speedup. Chunks are now sized to fill the pool, floored at 8
steps, and capped by the memory budget.

**Small jobs must skip the pool entirely.** Starting 22 workers that each parse
28,000 TLEs costs more than a short screen saves: a 30-step job took 19.8 s
through the pool and 1.0 s without it. Jobs below ~2M state vectors take the
single-process path automatically.

Why 6.1x and not 22x: worker startup is a fixed ~10 s, and the search is
memory-bandwidth bound, so cores contend for the same memory rather than
scaling linearly.

---

## Performance notes

**Memory is bounded by chunking, not by luck.** A full 72-hour window
propagated at once would allocate `N x T x 3 x 8` bytes twice over -- **5.8 GB**
at 30,000 objects -- so propagation is chunked along the time axis, sized to a
2 GB budget by default (`--chunk-steps`). Resident memory in the parent process
stays flat regardless of window length.

**The search dominates, not the physics.** In the single-process profile SGP4
propagation is 6.8% of wall clock and the spatial search is 92.1%. It is
memory-bandwidth bound on roughly 1.3 billion candidate pairs gathered across
the run, not compute bound -- which is why parallel scaling falls short of
linear.

**Finer time steps are cheaper, which is counterintuitive.** The screening
radius grows linearly with the step (`v_max * dt/2`), so candidate pairs per
step grow as roughly `dt^3`, while the number of steps only falls as `1/dt`.
Total work therefore *drops* as the step shrinks, until fixed per-step tree
construction takes over. Measured over a fixed forecast span:

| Step | Screening radius | Relative cost |
|---|---|---|
| 2.0 min | 965 km | 2.5x |
| 1.0 min | 485 km | 1.2x |
| **0.5 min** | **245 km** | **1.0x** (optimum) |
| 0.25 min | 125 km | 1.1x |

So `--step 0.5` is both faster than the 1-minute default *and* more accurate,
since it shortens the linear-motion extrapolation in stage 2. The default stays
at 1 minute to match the specification.

---

## Security

`.env` is gitignored and contains live Space-Track credentials. `data/` and
`logs/` are gitignored too, and so are the boxscore and CDM files and the
pipeline database, because the boxscore and CDMs are not basic SSA data and may
not be redistributed. Never commit any of them. If a credential is ever exposed,
rotate it at <https://www.space-track.org>.
