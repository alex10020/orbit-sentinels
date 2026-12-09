"""Orbital Sentinel -- 2028 forecast of the LEO population and its conjunction rate.

Built from ONE catalog snapshot plus the engine run on that snapshot:

  1. History.  The full GP catalog (decayed objects included) carries a launch
     and a decay date per object, so the number of objects in LEO can be counted
     month by month back to 1957. Debris inherits its parent's launch date, so
     debris is dated by its catalog number instead (numbers are issued in time
     order). Temporary analyst objects (80000-89999, 270000+) have no dates and
     are held flat.
  2. Population forecast.  Per group (Starlink, other constellations, other
     payloads, rocket bodies, debris, unknown), a linear and an exponential
     trend are fitted to the last 36 months and run to Dec 2028. The linear
     trend (net additions per year continue) is the headline; the exponential
     one (growth rate continues) bounds the other side. Payloads not yet
     identified ("OBJECT A") join the fleet that flew on the same launch.
  3. Conjunction forecast.  Close approaches between groups g and h scale with
     N_g * N_h (density squared, the kinetic-gas model). Today's engine run is
     the calibration point. The exponent is checked against today's data by
     comparing altitude shells of different density.

    python analysis/forecast_2028.py \
        --gp pipeline/data/raw/gp_catalog_20261209.json \
        --alerts pipeline/data/raw/conjunction_alerts_<run>.csv \
        --out analysis/output/forecast_20261209

Orbital data: U.S. Space Command, via Space-Track.org.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import matplotlib
matplotlib.use("Agg")  # file output only, no display needed
import matplotlib.dates  # noqa: E402
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

EARTH_R = 6378.137
LEO_MAX_PERIGEE_KM = 2000.0
HORIZON = pd.Timestamp("2028-12-31")
FIT_MONTHS = 36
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


def forecast(hist: pd.DataFrame, snapshot: pd.Timestamp) -> tuple[pd.DataFrame, dict]:
    future = pd.date_range(snapshot, HORIZON, freq="ME").append(pd.DatetimeIndex([HORIZON])).unique()
    fit_idx = hist.index[-(FIT_MONTHS + 1):]
    x_fit = (fit_idx - snapshot).days.values / 365.25          # years relative to the snapshot
    x_new = (future - snapshot).days.values / 365.25
    rows, params = [], {}
    for grp in GROUPS:
        y = hist.loc[fit_idx, grp].values.astype(float)
        if grp == "ANALYST":                                   # temporary objects: no history, held flat
            lin = exp = np.full_like(x_new, y[-1])
            params[grp] = {"today": int(y[-1]), "net_per_year": 0.0, "growth_pct_per_year": 0.0}
        else:
            b1, a1 = np.polyfit(x_fit, y, 1)                     # linear: constant net additions
            b2, a2 = np.polyfit(x_fit, np.log(np.maximum(y, 1)), 1)  # exponential: constant growth rate
            # anchor both at today's count so the forecast starts from the observed value
            lin = y[-1] + b1 * x_new
            exp = y[-1] * np.exp(b2 * x_new)
            params[grp] = {"today": int(y[-1]), "net_per_year": round(b1, 1),
                           "growth_pct_per_year": round(100 * (np.exp(b2) - 1), 1)}
        for t, l, e in zip(future, lin, exp):
            rows.append({"date": t, "group": grp, "linear": l, "exponential": e})
    fc = pd.DataFrame(rows)
    fc[["linear", "exponential"]] = fc[["linear", "exponential"]].clip(lower=0)
    return fc, params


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


def conjunctions(df: pd.DataFrame, alerts: pd.DataFrame, fc: pd.DataFrame, params: dict,
                 window_days: float, k: float) -> pd.DataFrame:
    grp = dict(zip(df.norad, df.group))
    g1, g2 = alerts.norad_1.map(grp).fillna("UNKNOWN"), alerts.norad_2.map(grp).fillna("UNKNOWN")
    pair = np.where(g1 <= g2, g1 + " x " + g2, g2 + " x " + g1)
    a = alerts.assign(pair=pair, ga=np.minimum(g1, g2), gb=np.maximum(g1, g2))
    end = fc[fc.date == HORIZON].set_index("group")
    rows = []
    for (p, ga, gb), d in a.groupby(["pair", "ga", "gb"]):
        today5, today1 = len(d) / window_days, (d.miss_distance_km < 1).sum() / window_days
        row = {"pair": p, "today_lt5km_per_day": today5, "today_lt1km_per_day": today1}
        for sc in ("linear", "exponential"):
            s = end.loc[ga, sc] / params[ga]["today"] * end.loc[gb, sc] / params[gb]["today"]
            row[f"y2028_{sc}_lt5km_per_day"] = today5 * s
            row[f"y2028_{sc}_lt1km_per_day"] = today1 * s
            row[f"y2028_{sc}_fitted_k_lt1km_per_day"] = today1 * s ** (k / 2)  # sensitivity: fitted exponent
        rows.append(row)
    return pd.DataFrame(rows).sort_values("today_lt1km_per_day", ascending=False)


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
    total = fc[fc.group != "ANALYST"].groupby("date", as_index=False)[["linear", "exponential"]].sum()
    colors = {**COLORS, "ALL LEO": INK2}
    names = {g: g.title() for g in GROUPS} | {"ALL LEO": "All LEO (excl. analyst objects)"}
    fig, axes = plt.subplots(2, 3, figsize=(12, 6.5), sharex=True)
    for ax, grp in zip(axes.flat, GROUPS[:5] + ["ALL LEO"]):
        h = hist.loc["2010":, grp]
        f = total if grp == "ALL LEO" else fc[fc.group == grp]
        band = f[["linear", "exponential"]]
        ax.fill_between(f.date, band.min(axis=1), band.max(axis=1), color=colors[grp], alpha=0.18, lw=0)
        ax.plot(h.index, h.values, color=colors[grp], lw=2)
        ax.plot(f.date, f.linear, color=colors[grp], lw=2, ls=(0, (4, 2)))
        ax.axvline(snapshot, color=INK2, lw=0.8, ls=":")
        end = f.iloc[-1]
        ax.annotate(f"{end.linear:,.0f}\nexp. {end.exponential:,.0f}", (f.date.iloc[-1], end.linear),
                    xytext=(4, 0), textcoords="offset points", fontsize=8, color=INK, va="center")
        ax.set_title(f"{names[grp]}  ·  today {int(h.iloc[-1]):,}", fontsize=10, color=INK, loc="left")
        ax.set_xlim(pd.Timestamp("2010-01-01"), HORIZON + pd.Timedelta(days=420))
        ax.xaxis.set_major_locator(matplotlib.dates.YearLocator(5))  # 2010, 2015, ... keeps labels apart
        ax.xaxis.set_major_formatter(matplotlib.dates.DateFormatter("%Y"))
        ax.yaxis.set_major_formatter(matplotlib.ticker.StrMethodFormatter("{x:,.0f}"))
        style(ax)
    fig.suptitle("Objects in LEO: history (solid), linear trend to 2028 (dashed), band up to the exponential trend",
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
    alerts = pd.read_csv(a.alerts)

    hist = history(df, snapshot)
    fc, params = forecast(hist, snapshot)
    fit = density_exponent(df, alerts)
    cj = conjunctions(df, alerts, fc, params, a.window_hours / 24, fit["k"])

    hist.loc["1990":].to_csv(a.out / "population_history_monthly.csv", index_label="date")
    fc.round(1).to_csv(a.out / "population_forecast_2028.csv", index=False)
    cj.round(2).to_csv(a.out / "conjunction_forecast_2028.csv", index=False)
    end = fc[fc.date == HORIZON].set_index("group")
    tot = {c: float(cj[c].sum()) for c in cj.columns if c != "pair"}
    summary = {
        "snapshot": f"{snapshot:%Y-%m-%d}", "horizon": f"{HORIZON:%Y-%m-%d}", "fit_months": FIT_MONTHS,
        "leo_today": {g: params[g]["today"] for g in GROUPS},
        "leo_2028": {g: {s: round(float(end.loc[g, s])) for s in ("linear", "exponential")} for g in GROUPS},
        "trend": params, "density_exponent": {k: v for k, v in fit.items() if k != "points"},
        "close_approaches_per_day": {k: round(v, 1) for k, v in tot.items()},
        "undated_objects": int((df.entry.isna() & ~df.analyst).sum()),
        "unidentified_payloads_assigned_by_launch": int(
            (df.name.str.startswith("OBJECT") & df.group.isin(["STARLINK", "OTHER CONSTELLATIONS"])).sum()),
        "source": "U.S. Space Command, via Space-Track.org",
    }
    (a.out / "forecast_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    chart_population(hist, fc, snapshot, a.out / "population_forecast_2028.png")
    chart_conjunctions(cj, a.out / "conjunctions_today_vs_2028.png")
    chart_density(fit, a.out / "density_exponent_check.png")
    print(json.dumps({k: summary[k] for k in ("leo_today", "leo_2028", "density_exponent",
                                              "close_approaches_per_day", "undated_objects", "unidentified_payloads_assigned_by_launch")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
