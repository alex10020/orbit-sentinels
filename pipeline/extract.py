"""Orbital Sentinel -- extraction: Space-Track -> landing zone (pipeline/data/raw/).

Downloads one snapshot of every Space-Track source in a single session and
saves each response byte for byte, named by source and UTC date:

    gp_catalog_YYYYMMDD.json            full GP catalog, decayed objects included
    boxscore_YYYYMMDD.csv               objects per owner (course use only)
    cdm_public_YYYYMMDDTHHMMSSZ.json    public CDMs (course use only)
    manifest_YYYYMMDD.json              URLs, times, sizes, SHA256 and record counts

It also refreshes the engine's caches (data/latest_catalog.json with the
on-orbit subset, data/latest_cdms.json) so that `main.py --full`, run right
after, screens exactly this snapshot without calling the API again.

    python pipeline/extract.py             # from the repository root
    python pipeline/extract.py --force     # overwrite today's files

Credentials come from .env (SPACETRACK_USER / SPACETRACK_PASS), never from code.
Space-Track allows 30 requests/min and 300/h; one run makes one login and
three queries, spaced by the engine's throttled client.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))  # reuse the engine's config and throttled client

import config  # noqa: E402
from ingestion import SpaceTrackClient, _write_cache  # noqa: E402

RAW = HERE / "data" / "raw"
Q = f"{config.API_BASE_URL}/basicspacedata/query/class"
GP_URL = f"{Q}/gp/orderby/NORAD_CAT_ID%20asc/format/json"   # no decay filter: history needs decayed objects
BOX_URL = f"{Q}/boxscore/format/csv"
CDM_URL = config.API_CDM_URL
BOX_COLUMNS = {"COUNTRY", "SPADOC_CD", "ORBITAL_TBA", "ORBITAL_PAYLOAD_COUNT", "ORBITAL_ROCKET_BODY_COUNT",
               "ORBITAL_DEBRIS_COUNT", "ORBITAL_TOTAL_COUNT", "DECAYED_PAYLOAD_COUNT",
               "DECAYED_ROCKET_BODY_COUNT", "DECAYED_DEBRIS_COUNT", "DECAYED_TOTAL_COUNT", "COUNTRY_TOTAL"}


def fetch(client: SpaceTrackClient, url: str) -> tuple[bytes, str]:
    """GET one query and return the raw body, retrying like the engine client."""
    if not client.login():
        raise SystemExit("Space-Track login failed: check SPACETRACK_USER / SPACETRACK_PASS in .env")
    for attempt in range(1, config.API_MAX_RETRIES + 1):
        client._throttle()  # same 3 s spacing as the engine
        started = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        resp = client.session.get(url, timeout=config.API_TIMEOUT_S)
        if resp.status_code == 200:
            return resp.content, started
        if resp.status_code in (429, 500, 502, 503, 504):
            time.sleep(2 ** attempt * 5)  # longer backoff on rate limit / server errors
            continue
        raise SystemExit(f"HTTP {resp.status_code} for {url.split('/class/')[1]}")
    raise SystemExit(f"Gave up after {config.API_MAX_RETRIES} attempts: {url.split('/class/')[1]}")


def json_list(body: bytes, what: str) -> list:
    payload = json.loads(body)
    if not isinstance(payload, list):  # Space-Track answers errors with an object
        raise SystemExit(f"{what}: expected a JSON list, got {str(payload)[:200]}")
    return payload


def save(path: Path, body: bytes, force: bool) -> None:
    if path.exists() and not force:
        raise SystemExit(f"{path.name} already exists; pass --force to overwrite it")
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(body)
    tmp.replace(path)  # atomic: a crash never leaves half a file in the landing zone


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Download one Space-Track snapshot into pipeline/data/raw/.")
    ap.add_argument("--force", action="store_true", help="overwrite files from the same day")
    a = ap.parse_args(argv)

    if not config.credentials_present():
        raise SystemExit(f"No Space-Track credentials: fill in SPACETRACK_USER and SPACETRACK_PASS in {ROOT / '.env'}")
    RAW.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    day, stamp = now.strftime("%Y%m%d"), now.strftime("%Y%m%dT%H%M%SZ")
    targets = {"gp": RAW / f"gp_catalog_{day}.json", "boxscore": RAW / f"boxscore_{day}.csv",
               "cdm": RAW / f"cdm_public_{stamp}.json"}
    if not a.force:  # check before downloading, so nothing is fetched for nothing
        clash = [p.name for p in (targets["gp"], targets["boxscore"]) if p.exists()]
        if clash:
            raise SystemExit(f"Already downloaded today: {', '.join(clash)} (use --force to replace)")

    manifest = {"snapshot_date": now.strftime("%Y-%m-%d"), "sources": {}}
    with SpaceTrackClient() as client:
        # 1. GP catalog
        body, t = fetch(client, GP_URL)
        gp = json_list(body, "gp")
        on_orbit = [r for r in gp if not r.get("DECAY_DATE")]
        save(targets["gp"], body, a.force)
        manifest["sources"]["gp"] = {"records": len(gp), "on_orbit": len(on_orbit), "decayed": len(gp) - len(on_orbit)}

        # 2. Boxscore (CSV straight from the API, no manual conversion any more)
        body, t2 = fetch(client, BOX_URL)
        header = next(csv.reader(io.StringIO(body.decode("utf-8-sig"))), [])
        missing = BOX_COLUMNS - {h.strip() for h in header}
        if missing:
            raise SystemExit(f"boxscore: missing columns {sorted(missing)}")
        save(targets["boxscore"], body, a.force)
        manifest["sources"]["boxscore"] = {"rows": body.decode("utf-8-sig").count("\n") - 1}

        # 3. Public CDMs, taken in the same session so their TCAs overlap the engine window
        body, t3 = fetch(client, CDM_URL)
        cdms = json_list(body, "cdm_public")
        save(targets["cdm"], body, a.force)
        manifest["sources"]["cdm"] = {"records": len(cdms)}

    urls = {"gp": GP_URL, "boxscore": BOX_URL, "cdm": CDM_URL}
    for (key, path), started in zip(targets.items(), (t, t2, t3)):
        raw = path.read_bytes()
        manifest["sources"][key].update(file=path.name, downloaded_utc=started, bytes=len(raw),
                                        sha256=hashlib.sha256(raw).hexdigest(),
                                        query=urls[key].split("/class/")[1])  # query only, never credentials
    (RAW / f"manifest_{day}.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    # Engine caches: same snapshot, so main.py does not hit the API again (cache < 8 h old)
    _write_cache(config.CATALOG_CACHE, on_orbit)
    _write_cache(config.CDM_CACHE, cdms)

    s = manifest["sources"]
    print(f"gp        {s['gp']['records']:>7,} records ({s['gp']['on_orbit']:,} on orbit)  -> {targets['gp'].name}")
    print(f"boxscore  {s['boxscore']['rows']:>7,} rows                          -> {targets['boxscore'].name}")
    print(f"cdm       {s['cdm']['records']:>7,} messages                      -> {targets['cdm'].name}")
    print(f"engine cache refreshed: {config.CATALOG_CACHE.name}, {config.CDM_CACHE.name}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
