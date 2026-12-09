"""Orbital Sentinel -- 2028 forecast of the LEO population and its conjunction rate.

Built from ONE catalog snapshot plus the engine run on that snapshot:

  1. History.  The full GP catalog (decayed objects included) carries a launch
     and a decay date per object, so the number of objects in LEO can be counted
     month by month back to 1957. Debris inherits its parent's launch date, so
     debris is dated by its catalog number instead (numbers are issued in time
     order). Temporary analyst objects (80000-89999, 270000+) have no dates and
     are held flat.
  2. Population forecast.  Per group (Starlink, other constellations, other
     payloads, rocket bodies, debris, unknown), four trend models are fitted to
     the last 36 months and run to Dec 2028, each starting from today's count:
       linear       net additions per year continue (the headline)
       exponential  the growth rate continues
       quadratic    additions keep accelerating at the fitted rate
       damped       Holt's damped trend: growth carries on but fades
     A backtest refits every model on the 36 months that ended a year earlier
     and scores its 12-month forecast against the catalogue. Payloads not yet
     identified ("OBJECT A") join the fleet that flew on the same launch.
  3. Conjunction and collision-risk forecast.  Close approaches between groups
     g and h scale with N_g * N_h (density squared, the kinetic-gas model).
     Today's engine run is the calibration point; the exponent is checked
     against today's data by comparing altitude shells of different density.
     The same scaling carries the summed collision probability (Pc per alert as
     pipeline/pg/pc.py computes it: sigma 1 km, hard-body radius from RCS), so
     the detection rate (close approaches the engine flags) and the risk are
     forecast month by month for every model.

    python analysis/forecast_2028.py \
        --gp pipeline/data/raw/gp_catalog_20261209.json \
        --alerts pipeline/data/raw/conjunction_alerts_<run>.csv \
        --out analysis/output/forecast_20261209

Orbital data: U.S. Space Command, via Space-Track.org.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # file output only, no display needed
import matplotlib.dates  # noqa: E402
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from scipy.optimize import minimize

ROOT = Path(__file__).resolve().parent.parent
EARTH_R = 6378.137
LEO_MAX_PERIGEE_KM = 2000.0
HORIZON = pd.Timestamp("2028-12-31")
FIT_MONTHS = 36
BACKTEST_MONTHS = 12
MODELS = ("linear", "exponential", "quadratic", "damped")
MODEL_NOTES = {"linear": "net additions per year continue", "exponential": "the growth rate continues",
               "quadratic": "additions keep accelerating", "damped": "growth carries on but fades (Holt)"}
# model lines: categorical slots 1-4 (adjacent pairs pass the CVD checks), told apart by dash pattern as well
MODEL_COLORS = dict(zip(MODELS, ["#257de0", "#f47230", "#00b894", "#f2a600"]))
MODEL_DASH = dict(zip(MODELS, [(0, (5, 2)), (0, (2, 2)), (0, (7, 2, 1, 2)), (0, (1, 1.5))]))
CONSTELLATIONS = ("KUIPER", "QIANFAN", "ONEWEB", "HULIANWANG")   # largest non-Starlink fleets in the catalog
GROUPS = ["STARLINK", "OTHER CONSTELLATIONS", "OTHER PAYLOADS", "ROCKET BODIES", "DEBRIS", "UNKNOWN", "ANALYST"]
# Reference categorical palette, fixed order (dataviz skill, light mode)
COLORS = dict(zip(GROUPS, ["#257de0", "#f47230", "#00b894", "#f2a600", "#ee7fac", "#008a17", "#6a4ce2"]))
INK, INK2, GRID = "#191919", "#666666", "#e6e6e6"


# --------------------------------------------------------------------------- #
# 1. Catalog -> dated objects
# --------------------------------------------------------------------------- #
def load_catalog(path: Path) -> pd.DataFrame:
    raw = pd.DataFrame(json.loads(path.read_text(encoding="utf-8")))
    df = pd.DataFrame({
        "norad": raw.NORAD_CAT_ID.astype(int),
        "name": raw.OBJECT_NAME.fillna(""),
        "launch_id": raw.OBJECT_ID.fillna("").str[:8],   # international designator YYYY-NNN = one launch
        "otype": raw.OBJECT_TYPE.fillna("UNKNOWN"),
        "launch": pd.to_datetime(raw.LAUNCH_DATE, errors="coerce"),
        "decay": pd.to_datetime(raw.DECAY_DATE, errors="coerce"),
        "perigee": pd.to_numeric(raw.PERIAPSIS, errors="coerce"),
        "apogee": pd.to_numeric(raw.APOAPSIS, errors="coerce"),
        "rcs": raw.RCS_SIZE if "RCS_SIZE" in raw else None,   # SMALL / MEDIUM / LARGE, for the hard-body radius
    })
    df["analyst"] = df.norad.between(80000, 89999) | (df.norad >= 270000)
    return df


def assign_group(df: pd.DataFrame) -> pd.Series:
    g = pd.Series("UNKNOWN", index=df.index)
    g[df.otype == "DEBRIS"] = "DEBRIS"
    g[df.otype == "ROCKET BODY"] = "ROCKET BODIES"
    pay = df.otype == "PAYLOAD"
    g[pay] = "OTHER PAYLOADS"
    g[pay & df.name.str.startswith(CONSTELLATIONS)] = "OTHER CONSTELLATIONS"
    g[pay & df.name.str.startswith("STARLINK")] = "STARLINK"
    # Payloads not yet identified ("OBJECT A") join the fleet that flew on the same launch
    fleet = g[pay & g.isin(["STARLINK", "OTHER CONSTELLATIONS"])].groupby(df.launch_id).agg(lambda x: x.mode()[0])
    unnamed = pay & df.name.str.startswith("OBJECT") & df.launch_id.isin(fleet.index)
    g[unnamed] = df.launch_id[unnamed].map(fleet)
    g[df.analyst] = "ANALYST"
    return g


def catalog_date(df: pd.DataFrame) -> pd.Series:
    """Date a catalog number was issued, from payloads and rocket bodies (catalogued right after launch)."""
    ref = df[df.otype.isin(["PAYLOAD", "ROCKET BODY"]) & df.launch.notna() & ~df.analyst].sort_values("norad")
    epoch = pd.Timestamp("1970-01-01")
    days = (ref.launch.cummax() - epoch).dt.days  # running max keeps the mapping monotone
    est = np.interp(df.norad, ref.norad, days)
    return pd.Series(epoch + pd.to_timedelta(np.round(est), unit="D"), index=df.index)


def prepare(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    df["group"] = assign_group(df)
    cat = catalog_date(df)
    launched = df.otype.isin(["PAYLOAD", "ROCKET BODY"]) & df.launch.notna()
    # payloads/rocket bodies enter at launch; debris and unknowns when their number was issued
    df["entry"] = np.where(launched, df.launch, np.maximum(df.launch.fillna(cat), cat))
    df["entry"] = pd.to_datetime(df.entry)
    df.loc[df.analyst, "entry"] = pd.NaT
    # LEO: current perigee for objects still up; decayed objects were in LEO by the time they came down
    df["leo"] = df.decay.notna() | (df.perigee <= LEO_MAX_PERIGEE_KM)
    return df


# --------------------------------------------------------------------------- #
# 2. Monthly history and trend forecast
# --------------------------------------------------------------------------- #
def history(df: pd.DataFrame, snapshot: pd.Timestamp) -> pd.DataFrame:
    t = pd.date_range("1957-10-31", snapshot, freq="ME").append(pd.DatetimeIndex([snapshot]))
    out = {}
    leo = df[df.leo & df.entry.notna()]
    for grp in GROUPS[:-1]:
        d = leo[leo.group == grp]
        ins = np.sort(d.entry.values)
        outs = np.sort(d.decay.dropna().values)
        out[grp] = np.searchsorted(ins, t.values, "right") - np.searchsorted(outs, t.values, "right")
    out["ANALYST"] = np.where(t == snapshot, int((df.analyst & df.decay.isna()).sum()), 0)
    return pd.DataFrame(out, index=t)


def holt_damped(y: np.ndarray) -> tuple[float, float]:
    """Additive damped-trend exponential smoothing (Gardner & McKenzie) on equally spaced values.

    Smoothing weights and damping phi minimise the one-step-ahead squared error; returns the
    final trend per step and phi. Phi is capped at 0.98, the usual upper bound.
    """
    scale = max(float(np.max(np.abs(y))), 1.0)                # work in units of the series maximum
    z = y / scale

    def run(p):
        a, b, phi = p
        lvl, tr, sse = z[0], z[1] - z[0], 0.0
        for v in z[1:]:
            f = lvl + phi * tr
            sse += (v - f) ** 2
            new = a * v + (1 - a) * f
            tr = b * (new - lvl) + (1 - b) * phi * tr
            lvl = new
        return sse, tr
    res = minimize(lambda p: run(p)[0], x0=[0.5, 0.2, 0.9], method="L-BFGS-B",
                   bounds=[(0.01, 1.0), (0.0, 1.0), (0.80, 0.98)])
    return run(res.x)[1] * scale, float(res.x[2])


def model_paths(x_fit: np.ndarray, y: np.ndarray, y_monthly: np.ndarray, x_new: np.ndarray) -> tuple[dict, dict]:
    """The four trend models fitted on one window, each anchored at the window's last value.

    x is in years from that last point; y_monthly holds the window's month-end values (equally
    spaced, for the damped trend). Counts are clipped at zero.
    """
    last = y[-1]
    b1 = np.polyfit(x_fit, y, 1)[0]                            # linear: constant net additions
    b2 = np.polyfit(x_fit, np.log(np.maximum(y, 1)), 1)[0]     # exponential: constant growth rate
    c = np.polyfit(x_fit, y, 2)                                # quadratic: constant acceleration
    tr, phi = holt_damped(y_monthly)
    h = x_new * 12                                             # months ahead
    paths = {
        "linear": last + b1 * x_new,
        "exponential": last * np.exp(b2 * x_new),
        "quadratic": last + np.polyval(c, x_new) - np.polyval(c, 0.0),
        # damped trend: the h-step forecast adds tr * (phi + phi^2 + ... + phi^h)
        "damped": last + tr * phi * (1 - phi ** h) / (1 - phi),
    }
    params = {"net_per_year": round(float(b1), 1), "growth_pct_per_year": round(100 * float(np.exp(b2) - 1), 1),
              "accel_per_year2": round(2 * float(c[0]), 1), "damped_trend_per_month": round(tr, 1),
              "damped_phi": round(phi, 3)}
    return {m: np.maximum(v, 0.0) for m, v in paths.items()}, params


def forecast(hist: pd.DataFrame, snapshot: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    # today first (every model equals the observed count there), then month-ends to the horizon
    future = (pd.DatetimeIndex([snapshot]).append(pd.date_range(snapshot, HORIZON, freq="ME"))
              .append(pd.DatetimeIndex([HORIZON])).unique())
    fit_idx = hist.index[-(FIT_MONTHS + 1):]                   # 36 month-ends and the snapshot
    x_fit = (fit_idx - snapshot).days.values / 365.25          # years relative to the snapshot
    x_new = (future - snapshot).days.values / 365.25
    rows, params = [], {}
    for grp in GROUPS:
        y = hist.loc[fit_idx, grp].values.astype(float)
        if grp == "ANALYST":                                   # temporary objects: no history, held flat
            paths = {m: np.full_like(x_new, y[-1]) for m in MODELS}
            params[grp] = {"today": int(y[-1]), "net_per_year": 0.0, "growth_pct_per_year": 0.0}
        else:
            paths, p = model_paths(x_fit, y, y[:-1], x_new)
            params[grp] = {"today": int(y[-1]), **p}
        for i, t in enumerate(future):
            rows.append({"date": t, "group": grp, **{m: paths[m][i] for m in MODELS}})
    return pd.DataFrame(rows), params


def backtest(hist: pd.DataFrame, months: int = BACKTEST_MONTHS) -> dict:
    """Refit every model on the 36 months that ended `months` months before the last month-end and score
    its forecast of the LEO total (analyst objects excluded) against the reconstructed history.

    The history is rebuilt from today's catalogue, so this tests the trend models, not what was known then.
    """
    me = hist.index[:-1]                                       # month-ends; the last row is the snapshot
    o = len(me) - 1 - months
    origin, fit_idx, test_idx = me[o], me[o - FIT_MONTHS:o + 1], me[o + 1:o + 1 + months]
    x_fit = (fit_idx - origin).days.values / 365.25
    x_new = (test_idx - origin).days.values / 365.25
    total = {m: np.zeros(len(test_idx)) for m in MODELS}
    for grp in GROUPS[:-1]:
        y = hist.loc[fit_idx, grp].values.astype(float)
        paths, _ = model_paths(x_fit, y, y, x_new)
        for m in MODELS:
            total[m] += paths[m]
    actual = hist.loc[test_idx, GROUPS[:-1]].sum(axis=1).values.astype(float)
    out = {"origin": f"{origin:%Y-%m}", "end": f"{test_idx[-1]:%Y-%m}", "months": months,
           "actual_end": int(actual[-1]), "models": {}}
    for m in MODELS:
        err = (total[m] - actual) / actual
        out["models"][m] = {"mape_pct": round(100 * float(np.mean(np.abs(err))), 2),
                            "end_error_pct": round(100 * float(err[-1]), 2),
                            "forecast_end": int(round(total[m][-1]))}
    return out


# --------------------------------------------------------------------------- #
# 3. Conjunctions: calibrate on today's run, scale with N_g * N_h
# --------------------------------------------------------------------------- #
def density_exponent(df: pd.DataFrame, alerts: pd.DataFrame) -> dict:
    """Fit encounter density vs object density across 25 km shells (near-circular objects only)."""
    up = df[df.decay.isna() & (df.perigee <= LEO_MAX_PERIGEE_KM) & ((df.apogee - df.perigee) < 100)]
    circ = set(up.norad)
    mean_alt = (up.perigee + up.apogee) / 2
    edges = np.arange(200, 2025, 25)
    n_obj, _ = np.histogram(mean_alt, edges)
    a = alerts[alerts.norad_1.isin(circ) & alerts.norad_2.isin(circ)]
    n_enc, _ = np.histogram(a.altitude_km, edges)
    vol = 4 / 3 * np.pi * ((EARTH_R + edges[1:]) ** 3 - (EARTH_R + edges[:-1]) ** 3)
    ok = (n_obj >= 30) & (n_enc >= 10)
    x, y = np.log(n_obj[ok] / vol[ok]), np.log(n_enc[ok] / vol[ok])
    (k, c), cov = np.polyfit(x, y, 1, cov=True)
    return {"k": float(k), "k_se": float(np.sqrt(cov[0, 0])), "shells": int(ok.sum()),
            "points": {"alt_km": ((edges[:-1] + edges[1:]) / 2)[ok].tolist(),
                       "obj_density": np.exp(x).tolist(), "enc_density": np.exp(y).tolist()}}


def add_pc(alerts: pd.DataFrame, df: pd.DataFrame) -> pd.DataFrame:
    """Pc per alert as pipeline/pg/pc.py computes it: sigma 1 km per object, hard-body radius from RCS_SIZE.

    pc.py lives with the database scripts and needs their requirements; without them the risk
    forecast is left out and everything else still runs.
    """
    sys.path.insert(0, str(ROOT / "pipeline" / "pg"))
    try:
        import pc                                              # noqa: PLC0415 (optional dependency)
    except ImportError as exc:
        print(f"collision risk skipped: {exc} (install pipeline/pg/requirements.txt)")
        return alerts
    rcs = dict(zip(df.norad, df.rcs))

    def hbr_m(norads: pd.Series) -> pd.Series:
        return norads.map(rcs).map(lambda v: pc.DEFAULT_HBR_M.get(v if isinstance(v, str) else None,
                                                                   pc.DEFAULT_HBR_M[None]))
    hbr_km = (hbr_m(alerts.norad_1) + hbr_m(alerts.norad_2)).values / 1000.0
    return alerts.assign(pc=pc.pc_2d(alerts.miss_distance_km.values, hbr_km, pc.sigma_c(1.0)))


def pair_rates(df: pd.DataFrame, alerts: pd.DataFrame, window_days: float) -> pd.DataFrame:
    """Today's rates per group pair (ga <= gb): close approaches under 5 and 1 km per day, summed Pc per day."""
    grp = dict(zip(df.norad, df.group))
    g1, g2 = alerts.norad_1.map(grp).fillna("UNKNOWN"), alerts.norad_2.map(grp).fillna("UNKNOWN")
    a = alerts.assign(ga=np.minimum(g1, g2), gb=np.maximum(g1, g2), lt1=alerts.miss_distance_km < 1)
    agg = {"lt5": ("lt1", "size"), "lt1": ("lt1", "sum")}
    if "pc" in a:
        agg["pc"] = ("pc", "sum")
    t = a.groupby(["ga", "gb"]).agg(**agg).reset_index()
    for c in agg:
        t[c] = t[c] / window_days
    return t


def growth_factors(fc: pd.DataFrame, params: dict) -> dict[str, pd.DataFrame]:
    """N_g(t) / N_g(today) per model: rows are the forecast dates, columns the groups."""
    today = pd.Series({g: max(params[g]["today"], 1) for g in GROUPS})
    return {m: fc.pivot(index="date", columns="group", values=m)[GROUPS] / today for m in MODELS}


def conjunctions(rates: pd.DataFrame, fc: pd.DataFrame, params: dict, k: float) -> pd.DataFrame:
    """Per group pair: today's rates and Dec 2028 under every model (k = 2, plus the fitted k for < 1 km)."""
    f = {m: g.loc[HORIZON] for m, g in growth_factors(fc, params).items()}
    rows = []
    for r in rates.itertuples(index=False):
        row = {"pair": f"{r.ga} x {r.gb}", "today_lt5km_per_day": r.lt5, "today_lt1km_per_day": r.lt1}
        if "pc" in rates:
            row["today_pc_sum_per_day"] = r.pc
        for m in MODELS:
            s = f[m][r.ga] * f[m][r.gb]
            row[f"y2028_{m}_lt5km_per_day"] = r.lt5 * s
            row[f"y2028_{m}_lt1km_per_day"] = r.lt1 * s
            row[f"y2028_{m}_fitted_k_lt1km_per_day"] = r.lt1 * s ** (k / 2)  # sensitivity: fitted exponent
            if "pc" in rates:
                row[f"y2028_{m}_pc_sum_per_day"] = r.pc * s
        rows.append(row)
    return pd.DataFrame(rows).sort_values("today_lt1km_per_day", ascending=False)


def conjunction_series(rates: pd.DataFrame, fc: pd.DataFrame, params: dict, k: float) -> pd.DataFrame:
    """Monthly totals per model to Dec 2028: detections (< 5 km, < 1 km per day) and summed Pc per day."""
    cols = [c for c in ("lt5", "lt1", "pc") if c in rates]
    names = {"lt5": "lt5km_per_day", "lt1": "lt1km_per_day", "pc": "pc_sum_per_day"}
    rows = []
    for m, f in growth_factors(fc, params).items():
        for kk, kname in ((2.0, "2"), (k, "fitted")):
            tot = {c: np.zeros(len(f)) for c in cols}
            for r in rates.itertuples(index=False):
                s = (f[r.ga].values * f[r.gb].values) ** (kk / 2)
                for c in cols:
                    tot[c] += getattr(r, c) * s
            for i, d in enumerate(f.index):
                rows.append({"date": d, "model": m, "k": kname, **{names[c]: tot[c][i] for c in cols}})
    return pd.DataFrame(rows)


# --------------------------------------------------------------------------- #
# Charts (static PNG, light mode, fixed categorical order)
# --------------------------------------------------------------------------- #
def style(ax):
    ax.grid(axis="y", color=GRID, lw=0.8)
    ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    for s in ("left", "bottom"):
        ax.spines[s].set_color(INK2)
    ax.tick_params(colors=INK2, labelsize=8)


def chart_population(hist, fc, snapshot, path):
    # five main groups plus a total panel; analyst objects have no history, so the total leaves them out
    hist = hist.assign(**{"ALL LEO": hist.drop(columns="ANALYST").sum(axis=1)})
    total = fc[fc.group != "ANALYST"].groupby("date", as_index=False)[list(MODELS)].sum()
    colors = {**COLORS, "ALL LEO": INK2}
    names = {g: g.title() for g in GROUPS} | {"ALL LEO": "All LEO (excl. analyst objects)"}
    fig, axes = plt.subplots(2, 3, figsize=(12, 6.5), sharex=True)
    for ax, grp in zip(axes.flat, GROUPS[:5] + ["ALL LEO"]):
        h = hist.loc["2010":, grp]
        f = total if grp == "ALL LEO" else fc[fc.group == grp]
        band = f[list(MODELS)]
        ax.fill_between(f.date, band.min(axis=1), band.max(axis=1), color=colors[grp], alpha=0.18, lw=0)
        ax.plot(h.index, h.values, color=colors[grp], lw=2)
        ax.plot(f.date, f.linear, color=colors[grp], lw=2, ls=(0, (4, 2)))
        ax.axvline(snapshot, color=INK2, lw=0.8, ls=":")
        end = f.iloc[-1]
        lo, hi = band.iloc[-1].min(), band.iloc[-1].max()
        ax.annotate(f"{end.linear:,.0f}\n{lo:,.0f}–{hi:,.0f}", (f.date.iloc[-1], end.linear),
                    xytext=(4, 0), textcoords="offset points", fontsize=8, color=INK, va="center")
        ax.set_title(f"{names[grp]}  ·  today {int(h.iloc[-1]):,}", fontsize=10, color=INK, loc="left")
        ax.set_xlim(pd.Timestamp("2010-01-01"), HORIZON + pd.Timedelta(days=420))
        ax.xaxis.set_major_locator(matplotlib.dates.YearLocator(5))  # 2010, 2015, ... keeps labels apart
        ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%Y"))
        ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))
        style(ax)
    fig.suptitle("Objects in LEO: history (solid), linear trend to 2028 (dashed), band across the four trend models",
                 fontsize=11, color=INK, x=0.01, ha="left")
    fig.text(0.01, 0.005, f"Snapshot {snapshot:%d %b %Y} (dotted line). Source: U.S. Space Command, via Space-Track.org",
             fontsize=7.5, color=INK2)
    fig.tight_layout(rect=(0, 0.02, 1, 0.95))
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def chart_conjunctions(cj, path):
    top = cj.head(8).iloc[::-1]
    y = np.arange(len(top))
    fig, ax = plt.subplots(figsize=(9, 4.6))
    lo = np.minimum(top.y2028_linear_lt1km_per_day, top.y2028_exponential_lt1km_per_day)
    hi = np.maximum(top.y2028_linear_lt1km_per_day, top.y2028_exponential_lt1km_per_day)
    err = [top.y2028_linear_lt1km_per_day - lo, hi - top.y2028_linear_lt1km_per_day]
    ax.barh(y + 0.2, top.today_lt1km_per_day, height=0.36, color=INK2, label="Today")
    ax.barh(y - 0.2, top.y2028_linear_lt1km_per_day, height=0.36, color=COLORS["STARLINK"],
            xerr=err, error_kw={"ecolor": INK, "lw": 1, "capsize": 3}, label="Dec 2028, linear (whisker: exponential)")
    for yi, (t, f, x) in enumerate(zip(top.today_lt1km_per_day, top.y2028_linear_lt1km_per_day, hi)):
        ax.text(t, yi + 0.2, f" {t:,.0f}", va="center", fontsize=8, color=INK)
        ax.text(x, yi - 0.2, f"  {f:,.0f}", va="center", fontsize=8, color=INK)  # right of the whisker
    ax.set_yticks(y, [p.title().replace(" X ", " × ") for p in top.pair], fontsize=8, color=INK)
    ax.xaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))
    ax.set_xlabel("Close approaches under 1 km per day", fontsize=9, color=INK2)
    ax.grid(axis="x", color=GRID, lw=0.8); ax.set_axisbelow(True)
    for s in ("top", "right"):
        ax.spines[s].set_visible(False)
    ax.tick_params(colors=INK2, labelsize=8)
    ax.legend(frameon=False, fontsize=8, loc="lower right")
    ax.set_title("Sub-1 km close approaches per day by object pair, today vs 2028", fontsize=11,
                 color=INK, loc="left")
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def chart_models(hist, fc, series, snapshot, path):
    """All LEO objects, close approaches under 1 km per day and the risk index, one line per model."""
    total = fc[fc.group != "ANALYST"].groupby("date")[list(MODELS)].sum()
    h = hist.drop(columns="ANALYST").sum(axis=1).loc["2018":]
    s2 = series[series.k == "2"]
    panels = [("Objects in LEO", None), ("Close approaches under 1 km per day", "lt1km_per_day")]
    if "pc_sum_per_day" in series:
        panels.append(("Collision risk (summed Pc), today = 100", "pc_sum_per_day"))
    fig, axes = plt.subplots(1, len(panels), figsize=(4.2 * len(panels), 3.8))
    for ax, (title, col) in zip(np.atleast_1d(axes), panels):
        if col is None:
            ax.plot(h.index, h.values, color=INK, lw=2, label="catalogued")
        ends = []
        for m in MODELS:
            if col is None:
                x, v = list(total.index), list(total[m].values)
            else:
                d = s2[s2.model == m]                          # the first row is today's run
                x, v = list(d.date), list(d[col].values)
                if col == "pc_sum_per_day":                    # an index: the absolute sum is not a collision count
                    v = [100 * u / v[0] for u in v]
            ax.plot(x, v, color=MODEL_COLORS[m], lw=2, ls=MODEL_DASH[m], label=m)
            ends.append((v[-1], x[-1]))
        # end labels, nudged apart so close values stay readable
        lo, hi = ax.get_ylim()
        gap, placed = 0.045 * (hi - lo), []
        for v, x in sorted(ends):
            y = max(v, placed[-1] + gap) if placed else v
            placed.append(y)
            ax.annotate(f"{v:,.0f}", (x, y), xytext=(3, 0), textcoords="offset points",
                        fontsize=7.5, color=INK, va="center", annotation_clip=False)
        ax.axvline(snapshot, color=INK2, lw=0.8, ls=":")
        ax.set_title(title, fontsize=9.5, color=INK, loc="left")
        ax.xaxis.set_major_locator(matplotlib.dates.YearLocator(1 if col else 2))
        ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%Y"))
        ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))
        style(ax)
    np.atleast_1d(axes)[0].legend(frameon=False, fontsize=7.5, loc="upper left")
    fig.text(0.01, 0.005, "Today's engine run scaled by N(g) × N(h) per group pair (k = 2). Pc: sigma 1 km per object. "
             "Source: U.S. Space Command, via Space-Track.org", fontsize=7, color=INK2)
    fig.tight_layout(rect=(0, 0.03, 1, 1))
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


def chart_density(fit, path):
    p = fit["points"]
    fig, ax = plt.subplots(figsize=(6, 4.4))
    ax.scatter(p["obj_density"], p["enc_density"], s=28, color=COLORS["STARLINK"], edgecolor="white", lw=1)
    xs = np.array([min(p["obj_density"]), max(p["obj_density"])])
    y0 = np.exp(np.mean(np.log(p["enc_density"])) - fit["k"] * np.mean(np.log(p["obj_density"])))
    ax.plot(xs, y0 * xs ** fit["k"], color=INK, lw=1.5)
    ax.set_xscale("log"); ax.set_yscale("log")
    ax.set_xlabel("Objects per km³ in the shell", fontsize=9, color=INK2)
    ax.set_ylabel("Close approaches per km³ (72 h)", fontsize=9, color=INK2)
    ax.set_title(f"Encounters grow with density^{fit['k']:.2f} ± {fit['k_se']:.2f} "
                 f"({fit['shells']} shells of 25 km)", fontsize=10, color=INK, loc="left")
    style(ax)
    fig.tight_layout()
    fig.savefig(path, dpi=150, facecolor="white")
    plt.close(fig)


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Forecast the LEO population and conjunction rate to 2028.")
    ap.add_argument("--gp", type=Path, required=True, help="full GP catalog JSON (decayed objects included)")
    ap.add_argument("--alerts", type=Path, required=True, help="engine alerts CSV from the same snapshot")
    ap.add_argument("--snapshot", help="snapshot date YYYY-MM-DD (default: from the file name)")
    ap.add_argument("--window-hours", type=float, default=72.0)
    ap.add_argument("--out", type=Path, required=True)
    a = ap.parse_args(argv)

    snapshot = pd.Timestamp(a.snapshot or a.gp.stem.split("_")[-1])
    a.out.mkdir(parents=True, exist_ok=True)
    df = prepare(load_catalog(a.gp))
    window_days = a.window_hours / 24
    alerts = add_pc(pd.read_csv(a.alerts), df)

    hist = history(df, snapshot)
    fc, params = forecast(hist, snapshot)
    bt = backtest(hist)
    fit = density_exponent(df, alerts)
    rates = pair_rates(df, alerts, window_days)
    cj = conjunctions(rates, fc, params, fit["k"])
    series = conjunction_series(rates, fc, params, fit["k"])

    hist.loc["1990":].to_csv(a.out / "population_history_monthly.csv", index_label="date")
    fc.round(1).to_csv(a.out / "population_forecast_2028.csv", index=False)
    cj.round(6).to_csv(a.out / "conjunction_forecast_2028.csv", index=False)
    series.round(6).to_csv(a.out / "conjunction_forecast_monthly.csv", index=False)
    end = fc[fc.date == HORIZON].set_index("group")
    tot = {c: float(cj[c].sum()) for c in cj.columns if c != "pair"}
    summary = {
        "snapshot": f"{snapshot:%Y-%m-%d}", "horizon": f"{HORIZON:%Y-%m-%d}", "fit_months": FIT_MONTHS,
        "models": {m: MODEL_NOTES[m] for m in MODELS},
        "leo_today": {g: params[g]["today"] for g in GROUPS},
        "leo_2028": {g: {m: round(float(end.loc[g, m])) for m in MODELS} for g in GROUPS},
        "trend": params, "backtest": bt, "density_exponent": {k: v for k, v in fit.items() if k != "points"},
        "close_approaches_per_day": {k: round(v, 6 if "pc_sum" in k else 1) for k, v in tot.items()},
        "pc_assumption": "sigma 1 km per object, hard-body radius from RCS_SIZE (pipeline/pg/pc.py)" if "pc" in rates else None,
        "undated_objects": int((df.entry.isna() & ~df.analyst).sum()),
        "unidentified_payloads_assigned_by_launch": int(
            (df.name.str.startswith("OBJECT") & df.group.isin(["STARLINK", "OTHER CONSTELLATIONS"])).sum()),
        "source": "U.S. Space Command, via Space-Track.org",
    }
    (a.out / "forecast_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    # compact inputs for the console dashboard, which recombines them per group, metric and model
    h10 = hist.loc["2010":]
    dash = {
        "snapshot": summary["snapshot"], "horizon": summary["horizon"], "window_days": window_days,
        "models": list(MODELS), "model_notes": MODEL_NOTES, "groups": GROUPS[:-1],
        "dates": [f"{d:%Y-%m-%d}" for d in sorted(fc.date.unique())],
        "population": {m: {g: fc[fc.group == g].sort_values("date")[m].round(1).tolist() for g in GROUPS[:-1]}
                       for m in MODELS},
        "history": {"dates": [f"{d:%Y-%m-%d}" for d in h10.index],
                    **{g: h10[g].astype(int).tolist() for g in GROUPS[:-1]}},
        "pairs": rates.round(8).to_dict(orient="records"),
        "k_fitted": round(fit["k"], 3), "k_se": round(fit["k_se"], 3), "backtest": bt,
    }
    (a.out / "forecast_series.json").write_text(json.dumps(dash), encoding="utf-8")

    chart_population(hist, fc, snapshot, a.out / "population_forecast_2028.png")
    chart_models(hist, fc, series, snapshot, a.out / "forecast_models_2028.png")
    chart_conjunctions(cj, a.out / "conjunctions_today_vs_2028.png")
    chart_density(fit, a.out / "density_exponent_check.png")
    print(json.dumps({k: summary[k] for k in ("leo_today", "leo_2028", "backtest", "density_exponent",
                                              "close_approaches_per_day", "undated_objects", "unidentified_payloads_assigned_by_launch")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
