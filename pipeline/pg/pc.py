"""Orbital Sentinel -- probability of collision (Pc) for every conjunction alert, under an assumed covariance.

    python pipeline/pg/pc.py                                  # every engine run in the database
    python pipeline/pg/pc.py --run 20261209T170441Z --sigma 1 --sensitivity 0.2,0.5,2

Applies 04_pc.sql, then for each engine run replaces its rows in pc_estimate (one transaction:
DELETE + COPY) and finally prints check V14 and the CDM comparison queries Q6/Q7 of 03_validation.sql,
plus a continuous 1-D fit of sigma to the CDM PCs.

Why an assumption: public GP/TLE element sets carry no covariance, so the position error has to be
assumed. pc is therefore an indicator under stated assumptions, not an operational Pc; pc_max is the
largest Pc any sigma could give, so it needs no sigma -- but it bounds ISOTROPIC covariances only.
An elongated covariance (TLE errors are mostly along-track) can give more: in the degenerate 1-D case
aligned with the miss vector, Pc ~ 2 HBR phi(d/s)/s peaks at s = d with about 0.48 HBR/d, against
HBR^2/(e d^2) for the isotropic family.

Method (2D Pc, short encounter). At TCA the miss vector (length d) lies in the encounter plane,
perpendicular to the relative velocity; for fast LEO encounters the relative motion is taken as
rectilinear over the encounter, so Pc is the probability mass of the 2D Gaussian relative-position
error inside a disc of radius HBR (Foster & Estes 1992, NASA JSC-25898). With an isotropic combined
covariance sigma_c^2 * I, |r|^2 / sigma_c^2 is non-central chi-square with 2 degrees of freedom and
non-centrality (d/sigma_c)^2, hence

    Pc = ncx2.cdf((HBR/sigma_c)^2, df=2, nc=(d/sigma_c)^2)      ( = 1 - Q1(d/sigma_c, HBR/sigma_c), Marcum Q )
    d = 0:  Pc = chi2.cdf((HBR/sigma_c)^2, df=2) = 1 - exp(-HBR^2 / (2 sigma_c^2))

Tiny values: scipy's ncx2.cdf (Boost) returns exactly 0 below about 1e-45. Where it gives < 1e-30 and
HBR <= d/2, the series 1 - Q1(a, b) = exp(-(a^2+b^2)/2) * sum_{k>=1} (b/a)^k I_k(ab) is used instead,
with exponentially scaled Bessel functions (scipy.special.ive); the two agreed to better than 1e-12
(relative) wherever ncx2.cdf was above 1e-30 in tests over HBR/d <= 0.5.

pc_max. Pc depends on sigma_c only through a = d/sigma_c and b = HBR/sigma_c = rho*a with rho = HBR/d,
so its maximum over sigma depends on rho alone: pc_max = max_a ncx2.cdf((rho a)^2, 2, a^2). It is
computed NUMERICALLY (vectorised golden-section search over ln a in [0, ln(2 + 2/sqrt(1 - rho))], a
bracket that contained the maximiser in a dense-scan test over 1e-5 <= rho <= 0.999999). For rho > 1 (the
miss lies inside the combined hard body) the supremum is approached as sigma -> 0 and equals 1
(1/2 for rho = 1). Closed form for HBR << d, printed as a check: Pc ~ (HBR^2 / (2 sigma_c^2)) *
exp(-d^2 / (2 sigma_c^2)) is largest at sigma_c = d / sqrt(2), giving pc_max ~ HBR^2 / (e d^2), the
isotropic case of the maximum-probability analysis of Alfano (2005), "Relating position uncertainty to
maximum conjunction probability", Journal of the Astronautical Sciences 53(2).

Assumptions (all configurable by flags where marked):
  * no real covariance: sigma is assumed (--sigma, default 1 km; --sensitivity 0.2,0.5,2 km);
  * isotropic, uncorrelated errors, the same sigma for both objects: sigma_c^2 = sigma_1^2 + sigma_2^2 = 2 sigma^2.
    Real TLE errors are mostly along-track and grow with propagation time; a constant sigma ignores both;
  * the 2D (rectilinear) model needs a fast encounter; slow, co-orbital pairs are outside its validity;
  * d is the engine's SGP4 miss distance at its TCA, not the CDM's (special-perturbations) miss distance;
  * hard-body radius per object from Space-Track RCS_SIZE (bins: SMALL < 0.1 m^2, MEDIUM 0.1-1 m^2,
    LARGE > 1 m^2, i.e. equivalent-disc radius sqrt(RCS/pi) < 0.18 m, 0.18-0.56 m, > 0.56 m).
    Defaults SMALL 0.5 m, MEDIUM 1.5 m, LARGE 5 m, unknown 1.5 m (--hbr-small/medium/large/unknown):
    about 3x the equivalent-disc radius at the top of each bin, because a hard body must enclose the
    whole object (panels, booms, long stages) and radar cross-section understates irregular shapes;
    LARGE 5 m encloses a ~10 m upper stage or bus; unknown takes the middle class. HBR = r1 + r2.
    rcs_size comes from space_object (the latest snapshot's value). For HBR << d, Pc scales with HBR^2,
    so the HBR choice trades off against sigma in the CDM fit.
Sigma rows: the default sigma for every alert; the sensitivity sigmas for alerts with miss distance below
--sensitivity-max-miss-km (default 1 km) and for every alert matched to a public CDM encounter (same
snapshot and pair, |delta TCA| <= 30 min, as check V12), so the CDM comparison has every sigma.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import numpy as np
import psycopg
from dotenv import load_dotenv
from scipy.optimize import minimize_scalar
from scipy.special import ive
from scipy.stats import chi2, ncx2

from validate import queries          # same "-- name:" parser as the validation runner

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
DEFAULT_HBR_M = {"SMALL": 0.5, "MEDIUM": 1.5, "LARGE": 5.0, None: 1.5}
NCX2_TAIL = 1e-30                      # below this, Boost's ncx2 CDF loses digits (exact 0 below ~1e-45)
REPORT_QUERIES = ("V14", "Q6", "Q7")


# --------------------------------------------------------------------------- #
# numerics
# --------------------------------------------------------------------------- #
def _marcum_complement(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """1 - Q1(a, b) by its Bessel series; accurate in the far tail when b < a (used for b <= a/2)."""
    x, r = a * b, b / a
    total, rk = np.zeros_like(a), np.ones_like(a)
    for k in range(1, 400):
        rk = rk * r
        term = rk * ive(k, x)                        # ive(k, x) = I_k(x) * exp(-x): no overflow
        total += term
        if np.all(term <= 1e-17 * total):            # terms shrink at least like (b/a)^k
            break
    # exp(-(a^2+b^2)/2) * I_k(ab) = ive(k, ab) * exp(-(a-b)^2/2)
    return total * np.exp(-0.5 * (a - b) ** 2)


def pc_2d(miss_km: np.ndarray, hbr_km: np.ndarray, sigma_c_km: float | np.ndarray) -> np.ndarray:
    """2D Pc of a disc of radius hbr centred on the origin, isotropic Gaussian error sigma_c, mean at distance miss."""
    miss_km, hbr_km = np.asarray(miss_km, float), np.asarray(hbr_km, float)
    a = miss_km / sigma_c_km
    b = np.broadcast_to(hbr_km / sigma_c_km, a.shape)
    out = np.empty_like(a)
    zero = a == 0
    out[zero] = chi2.cdf(b[zero] ** 2, 2)                          # centred miss: central chi-square
    nz = ~zero
    out[nz] = ncx2.cdf(b[nz] ** 2, 2, a[nz] ** 2)
    tail = nz & (out < NCX2_TAIL) & (b <= 0.5 * a)
    # the series sum is <= (b/a)/(1-b/a) <= 1 here, so once exp(-(a-b)^2/2) underflows the Pc is below double range
    under = tail & (0.5 * (a - b) ** 2 > 700)
    out[under] = 0.0
    tail &= ~under
    if tail.any():
        out[tail] = _marcum_complement(a[tail], b[tail])
    return np.clip(out, 0.0, 1.0)


def pc_max_over_sigma(miss_km: np.ndarray, hbr_km: np.ndarray, iters: int = 60) -> np.ndarray:
    """Maximum of pc_2d over sigma_c: a function of rho = HBR/d only (golden-section search on ln(d/sigma_c))."""
    miss_km, hbr_km = np.asarray(miss_km, float), np.asarray(hbr_km, float)
    with np.errstate(divide="ignore"):
        rho = hbr_km / miss_km                       # d = 0 gives inf: handled with rho > 1 below
    out = np.where(rho > 1, 1.0, np.where(rho == 1, 0.5, 0.0))
    m = rho < 1
    if m.any():
        r = rho[m]

        def f(t):                                    # Pc at a = exp(t), b = rho * a
            a = np.exp(t)
            return pc_2d(a, r * a, 1.0)
        g = (np.sqrt(5.0) - 1) / 2
        # the maximiser a* grows with rho from sqrt(2) (rho -> 0); 2 + 2/sqrt(1-rho) stays above it (checked
        # against a dense scan), capped at 1e4 (a* > 1e4 only when d and HBR agree to ~1e-8)
        lo = np.zeros_like(r)
        hi = np.log(np.minimum(2.0 + 2.0 / np.sqrt(1.0 - r), 1e4))
        c, d = hi - g * (hi - lo), lo + g * (hi - lo)
        fc, fd = f(c), f(d)
        for _ in range(iters):
            left = fc >= fd                          # the maximum lies in [lo, d]
            hi, lo = np.where(left, d, hi), np.where(left, lo, c)
            new_c = np.where(left, hi - g * (hi - lo), d)
            new_d = np.where(left, c, lo + g * (hi - lo))
            fn = f(np.where(left, new_c, new_d))     # one new evaluation per element and iteration
            fc, fd = np.where(left, fn, fd), np.where(left, fc, fn)
            c, d = new_c, new_d
        out[m] = np.maximum(fc, fd)
    return out


def sigma_c(sigma_km: float) -> float:
    """Combined per-axis sigma of the relative position: sigma_1 = sigma_2 = sigma, independent."""
    return float(np.sqrt(2.0) * sigma_km)


# --------------------------------------------------------------------------- #
# database
# --------------------------------------------------------------------------- #
ALERT_SQL = """
SELECT a.norad_1, a.norad_2, a.miss_distance_km, o1.rcs_size, o2.rcs_size,
       EXISTS (SELECT 1 FROM v_cdm_encounter c
               WHERE c.snapshot_id = a.snapshot_id AND c.norad_1 = a.norad_1 AND c.norad_2 = a.norad_2
                 AND abs(EXTRACT(EPOCH FROM (a.tca_utc - c.tca_utc))) <= 1800) AS cdm_matched
FROM conjunction_alert a
JOIN space_object o1 ON o1.norad_cat_id = a.norad_1
JOIN space_object o2 ON o2.norad_cat_id = a.norad_2
WHERE a.engine_run_id = %s
ORDER BY a.norad_1, a.norad_2
"""
COLS = ["engine_run_id", "norad_1", "norad_2", "sigma_km", "hbr_m", "pc", "pc_max"]


def load_run(con, run: str, sigma: float, sens: list[float], max_miss_km: float, hbr_m: dict) -> dict:
    t0 = time.perf_counter()
    rows = con.execute(ALERT_SQL, (run,)).fetchall()
    con.commit()                                            # end the read, so transaction() below is a real one, not a savepoint
    n1 =np.array([r[0] for r in rows], dtype=np.int64)
    n2 = np.array([r[1] for r in rows], dtype=np.int64)
    miss = np.array([r[2] for r in rows], dtype=float)
    hbr = np.array([hbr_m.get(r[3], hbr_m[None]) + hbr_m.get(r[4], hbr_m[None]) for r in rows], dtype=float)
    matched = np.array([r[5] for r in rows], dtype=bool)
    t1 = time.perf_counter()

    pmax = pc_max_over_sigma(miss, hbr / 1000.0)          # independent of sigma: once per alert
    subset = (miss < max_miss_km) | matched
    sets = [(sigma, np.ones(len(rows), bool))] + [(s, subset) for s in sens if s != sigma]
    out, stats = [], {}
    for s, mask in sets:
        p = pc_2d(miss[mask], hbr[mask] / 1000.0, sigma_c(s))
        stats[s] = (int(mask.sum()), p)
        out.append((s, mask, p))
    t2 = time.perf_counter()

    # COPY text built in one block; .tolist() gives Python floats, whose repr round-trips exactly.
    # Values below 1e-300 are flushed to 0 to keep subnormals out of float8 input.
    # Most of the load time is the per-row foreign-key check against the partitioned conjunction_alert.
    lines = []
    for s, mask, p in out:
        p = np.where(p < 1e-300, 0.0, p)
        lines += [f"{run}\t{k1}\t{k2}\t{s!r}\t{h!r}\t{pc!r}\t{pm!r}\n" for k1, k2, h, pc, pm in
                  zip(n1[mask].tolist(), n2[mask].tolist(), hbr[mask].tolist(), p.tolist(), pmax[mask].tolist())]
    with con.transaction():                                 # replace the run's rows atomically
        con.execute("DELETE FROM pc_estimate WHERE engine_run_id = %s", (run,))
        with con.cursor().copy(f"COPY pc_estimate ({', '.join(COLS)}) FROM STDIN") as cp:
            cp.write("".join(lines))
    t3 = time.perf_counter()
    p_def = stats[sigma][1]
    return {"alerts": len(rows), "rows": sum(v[0] for v in stats.values()), "per_sigma": {s: v[0] for s, v in stats.items()},
            "cdm_matched": int(matched.sum()), "pc_max_default": float(p_def.max()) if len(p_def) else None,
            "pc_ge_1e4": int((p_def >= 1e-4).sum()), "pc_ge_1e5": int((p_def >= 1e-5).sum()),
            "t_fetch": t1 - t0, "t_compute": t2 - t1, "t_load": t3 - t2, "miss": miss, "hbr": hbr, "pmax": pmax}


def show(con, name: str, sql: str) -> tuple[list[str], list[tuple]]:
    """Run one named query and print it the way validate.py does."""
    t0 = time.perf_counter()
    cur = con.execute(sql)
    rows, cols = cur.fetchall(), [d.name for d in cur.description]
    print(f"\n== {name}  ({(time.perf_counter() - t0) * 1000:.0f} ms)")
    print(" | ".join(cols))
    for r in rows:
        print(" | ".join("" if v is None else str(v) for v in r))
    return cols, rows


def fit_sigma(con, cols: list[str], rows: list[tuple], sigma: float) -> None:
    """Continuous 1-D fit: the sigma minimising the RMS of log10(our Pc / CDM PC) over Q6's matched encounters."""
    if not rows:
        print("\nno matched CDM encounters: nothing to fit")
        return
    ix = {c: cols.index(c) for c in ("engine_run_id", "norad_1", "norad_2", "cdm_max_pc")}
    by_run: dict[str, list] = {}
    for r in rows:
        if r[ix["cdm_max_pc"]] is not None and r[ix["cdm_max_pc"]] > 0:
            by_run.setdefault(r[ix["engine_run_id"]], []).append(r)
    for run, rs in sorted(by_run.items()):
        # raw miss distance and HBR (Q6 shows them rounded)
        got = con.execute(
            "SELECT a.miss_distance_km, p.hbr_m FROM unnest(%s::int[], %s::int[]) AS k(n1, n2) "
            "JOIN conjunction_alert a ON a.engine_run_id = %s AND a.norad_1 = k.n1 AND a.norad_2 = k.n2 "
            "JOIN pc_estimate p ON p.engine_run_id = a.engine_run_id AND p.norad_1 = a.norad_1 "
            " AND p.norad_2 = a.norad_2 AND p.sigma_km = %s ORDER BY k.n1, k.n2",
            ([r[ix["norad_1"]] for r in rs], [r[ix["norad_2"]] for r in rs], run, sigma)).fetchall()
        cdm = dict(((r[ix["norad_1"]], r[ix["norad_2"]]), r[ix["cdm_max_pc"]]) for r in rs)
        keys = sorted(cdm)
        if len(got) != len(keys):
            print(f"\n{run}: {len(keys) - len(got)} matched encounters lack a pc row at sigma {sigma}; fit skipped")
            continue
        miss = np.array([g[0] for g in got]); hbr = np.array([g[1] for g in got]) / 1000.0
        log_cdm = np.log10([cdm[k] for k in keys])

        def rms(log_s):
            p = np.maximum(pc_2d(miss, hbr, sigma_c(np.exp(log_s))), 1e-300)   # floor keeps log finite
            return float(np.sqrt(np.mean((np.log10(p) - log_cdm) ** 2)))
        grid = np.log(np.geomspace(0.01, 50.0, 801))       # coarse scan first: the objective need not be convex
        i = int(np.argmin([rms(g) for g in grid]))
        res = minimize_scalar(rms, bounds=(grid[max(i - 1, 0)], grid[min(i + 1, len(grid) - 1)]), method="bounded")
        s_best = float(np.exp(res.x))
        ratio = pc_2d(miss, hbr, sigma_c(s_best)) / 10 ** log_cdm
        print(f"\n== continuous fit, {run}: {len(keys)} encounters with CDM PC > 0, sigma searched 0.01-50 km")
        print(f"best sigma {s_best:.4g} km per object and axis (sigma_c {sigma_c(s_best):.4g} km): "
              f"RMS log10 error {res.fun:.3f}, ratio ours/CDM median {np.median(ratio):.3g} "
              f"(range {ratio.min():.3g} .. {ratio.max():.3g})")


# --------------------------------------------------------------------------- #
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Estimate Pc for every conjunction alert under an assumed covariance.")
    ap.add_argument("--run", action="append", help="engine_run_id (repeatable); default: every engine run")
    ap.add_argument("--sigma", type=float, default=1.0, help="default 1-sigma error per object and axis, km (all alerts)")
    ap.add_argument("--sensitivity", default="0.2,0.5,2", help="extra sigmas, km, comma-separated ('' for none)")
    ap.add_argument("--sensitivity-max-miss-km", type=float, default=1.0,
                    help="sensitivity sigmas for alerts with miss below this (plus every CDM-matched alert)")
    for k in ("small", "medium", "large", "unknown"):
        ap.add_argument(f"--hbr-{k}", type=float, default=DEFAULT_HBR_M[None if k == "unknown" else k.upper()],
                        help=f"hard-body radius of a {k.upper() if k != 'unknown' else 'NULL'} RCS object, m")
    a = ap.parse_args(argv)
    sens = [float(x) for x in a.sensitivity.split(",") if x.strip()]
    if a.sigma <= 0 or any(s <= 0 for s in sens):
        ap.error("sigmas must be > 0")
    hbr_m = {"SMALL": a.hbr_small, "MEDIUM": a.hbr_medium, "LARGE": a.hbr_large, None: a.hbr_unknown}
    if min(hbr_m.values()) <= 0:
        ap.error("hard-body radii must be > 0")
    if a.sigma != 1.0:
        print(f"note: v_alert_pc and check V14 read the sigma = 1 km rows; --sigma {a.sigma} does not fill them")

    load_dotenv(ROOT / ".env")
    t_start = time.perf_counter()
    with psycopg.connect(dbname=os.getenv("PGDATABASE", "orbital_sentinel")) as con:
        con.execute((HERE / "04_pc.sql").read_text(encoding="utf-8"))
        con.commit()
        known = [r[0] for r in con.execute("SELECT engine_run_id FROM engine_run ORDER BY 1")]
        runs = a.run or known
        if missing := [r for r in runs if r not in known]:
            print(f"unknown engine run(s): {', '.join(missing)}")
            return 1
        print(f"HBR per object (m): SMALL {a.hbr_small}, MEDIUM {a.hbr_medium}, LARGE {a.hbr_large}, "
              f"unknown {a.hbr_unknown};  sigma {a.sigma} km (all alerts), sensitivity {sens} km "
              f"(miss < {a.sensitivity_max_miss_km} km or CDM-matched)")
        checks = []
        for run in runs:
            s = load_run(con, run, a.sigma, sens, a.sensitivity_max_miss_km, hbr_m)
            per = ", ".join(f"{k:g} km: {v:,}" for k, v in s["per_sigma"].items())
            print(f"[pc] {run}: {s['alerts']:,} alerts, {s['rows']:,} rows ({per}); CDM-matched alerts {s['cdm_matched']}; "
                  f"at sigma {a.sigma:g} km max pc {s['pc_max_default']:.3e}, pc >= 1e-4: {s['pc_ge_1e4']:,}, "
                  f">= 1e-5: {s['pc_ge_1e5']:,}; fetch {s['t_fetch']:.1f}s compute {s['t_compute']:.1f}s "
                  f"load {s['t_load']:.1f}s")
            checks.append(s)
        # numerical pc_max vs its closed form HBR^2/(e d^2), where that form applies (HBR << d)
        miss = np.concatenate([s["miss"] for s in checks]); hbr = np.concatenate([s["hbr"] for s in checks]) / 1000
        pmax = np.concatenate([s["pmax"] for s in checks])
        small = hbr / miss < 0.01
        if small.any():
            rel = np.abs(pmax[small] / (hbr[small] ** 2 / (np.e * miss[small] ** 2)) - 1)
            print(f"pc_max check: numerical vs HBR^2/(e d^2) for {small.sum():,} alerts with HBR/d < 0.01: "
                  f"max relative difference {rel.max():.1e}")
        print(f"total {time.perf_counter() - t_start:.1f}s")

        named = dict((n.split()[0], (n, q)) for n, q in queries((HERE / "03_validation.sql").read_text(encoding="utf-8")))
        q6 = None
        for key in REPORT_QUERIES:
            if key in named:
                res = show(con, *named[key])
                q6 = res if key == "Q6" else q6
        if q6:
            fit_sigma(con, *q6, sigma=a.sigma)
    return 0


if __name__ == "__main__":
    sys.exit(main())
