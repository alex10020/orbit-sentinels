"""Orbital Sentinel -- raw document store in MongoDB (local server or Atlas).

Keeps every source record exactly as Space-Track published it, so nothing is lost
to the relational model (the A1 version cut rejected records at 4,000 characters):

    python pipeline/mongo/load_raw.py --landing pipeline/data/raw      # load everything new
    python pipeline/mongo/load_raw.py --landing pipeline/data/raw --dry-run   # count only, no connection
    python pipeline/mongo/load_raw.py --verify                          # per-snapshot counts vs PostgreSQL

Collections (database MONGODB_DB, default orbital_sentinel_raw):
    raw_file     one document per landing-zone file: _id = SHA256, name, source, snapshot, bytes,
                 download time, records. A file whose hash is here is never loaded twice.
    gp_raw       one document per element set (_id = GP_ID) holding the whole original record, plus
                 the snapshots it appeared in. An element set unchanged between downloads is stored
                 once, which keeps two snapshots inside the 512 MB of a free Atlas cluster.
    gp_conflict  a GP_ID re-published with different content (kept, never overwritten).
    cdm_raw      one document per CDM (_id = CDM_ID), whole record.
    boxscore_raw one document per owner row per snapshot (_id = "<snapshot>:<SPADOC_CD>").
    engine_raw   engine run summaries (JSON) and logs (text), _id = run id.
The engine's alert CSVs are our own output, not raw source data; they live in PostgreSQL.

Connection: MONGODB_URI in .env (mongodb+srv://... for Atlas, mongodb://localhost:27017 for a
local server). Data: U.S. Space Command, via Space-Track.org -- keep the cluster private.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent.parent
BATCH = 2000
FILE_KINDS = [  # (source, pattern); the date in the name is the snapshot
    ("gp", re.compile(r"^gp_catalog_(\d{8})\.json$")),
    ("boxscore", re.compile(r"^boxscore_(\d{8})\.csv$")),
    ("cdm", re.compile(r"^cdm_public_(\d{8})T\d{6}Z\.json$")),
    ("engine_run", re.compile(r"^engine_run_((\d{8})T\d{6}Z)\.(json|log)$")),
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def classify(path: Path):
    for source, pat in FILE_KINDS:
        m = pat.match(path.name)
        if m:
            snap = m.group(2) if source == "engine_run" else m.group(1)
            return source, snap, m
    return None


def downloaded_utc(path: Path, source: str, snap: str):
    """Download time from the extraction manifest, when the file came with one."""
    manifest = path.with_name(f"manifest_{snap}.json")
    if manifest.exists():
        entry = json.loads(manifest.read_text(encoding="utf-8")).get("sources", {}).get(source)
        if entry and entry.get("file") == path.name:
            return entry["downloaded_utc"]
    return None


def documents(path: Path, source: str, snap: str, match):
    """Yield (collection, filter, update) triples for one file, plus the record count."""
    if source == "gp":
        for r in json.loads(path.read_text(encoding="utf-8")):
            # whole record kept as published (strings); snapshots accumulate across downloads
            yield "gp_raw", {"_id": int(r["GP_ID"])}, r, snap
    elif source == "cdm":
        for r in json.loads(path.read_text(encoding="utf-8")):
            yield "cdm_raw", {"_id": int(r["CDM_ID"])}, r, snap
    elif source == "boxscore":
        for r in csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig"))):
            yield "boxscore_raw", {"_id": f"{snap}:{r['SPADOC_CD']}"}, r, snap
    elif source == "engine_run":
        run_id, ext = match.group(1), match.group(3)
        text = path.read_text(encoding="utf-8", errors="replace")
        body = json.loads(text) if ext == "json" else {"log_text": text}
        yield "engine_raw", {"_id": run_id}, body, snap


def plan(landing: Path):
    """Landing-zone files in load order (snapshot, then source)."""
    order = {"gp": 0, "boxscore": 1, "cdm": 2, "engine_run": 3}
    found = []
    for p in landing.iterdir():
        c = classify(p)
        if c:
            found.append((c[1], order[c[0]], p, c))
    return [(p, c) for _, _, p, c in sorted(found, key=lambda x: (x[0], x[1], x[2].name))]


def connect():
    load_dotenv(ROOT / ".env")
    uri = os.getenv("MONGODB_URI")
    if not uri:
        raise SystemExit("MONGODB_URI is not set in .env (see .env.example).")
    from pymongo import MongoClient
    kw = {"serverSelectionTimeoutMS": 15000, "appname": "orbital-sentinel"}
    if uri.startswith("mongodb+srv://"):
        import certifi                                           # Atlas TLS: use a known CA bundle on Windows
        kw["tlsCAFile"] = certifi.where()
    client = MongoClient(uri, **kw)
    client.admin.command("ping")
    return client, client[os.getenv("MONGODB_DB", "orbital_sentinel_raw")]


def ensure_indexes(db) -> None:
    db.gp_raw.create_index("norad_cat_id")
    db.gp_raw.create_index("snapshots")
    db.cdm_raw.create_index("snapshot")
    db.boxscore_raw.create_index("snapshot")


def load_file(db, path: Path, cls) -> None:
    from pymongo import UpdateOne
    from pymongo.errors import BulkWriteError
    source, snap, match = cls
    digest = sha256(path)
    if db.raw_file.find_one({"_id": digest}, {"_id": 1}):
        print(f"[{source}] {path.name} already stored -- skipped")
        return
    t0 = time.perf_counter()
    ops, n, conflicts = {}, 0, 0
    stored_gp = {}
    if source == "gp":
        # existing element sets with the same GP_ID: unchanged ones only gain this snapshot
        ids = [int(r["GP_ID"]) for r in json.loads(path.read_text(encoding="utf-8"))]
        for i in range(0, len(ids), 20000):
            for d in db.gp_raw.find({"_id": {"$in": ids[i:i + 20000]}}, {"record": 1}):
                stored_gp[d["_id"]] = d["record"]
    for coll, flt, body, _ in documents(path, source, snap, match):
        n += 1
        if coll == "gp_raw":
            old = stored_gp.get(flt["_id"])
            if old is not None and old != body:
                conflicts += 1                                   # same GP_ID, different content: keep both
                ops.setdefault("gp_conflict", []).append(UpdateOne(
                    {"_id": f"{flt['_id']}:{snap}"},
                    {"$setOnInsert": {"gp_id": flt["_id"], "snapshot": snap, "record": body, "file_sha256": digest}},
                    upsert=True))
            update = {"$setOnInsert": {"norad_cat_id": int(body["NORAD_CAT_ID"]), "record": body,
                                       "first_file_sha256": digest},
                      "$addToSet": {"snapshots": snap}}
        else:
            update = {"$setOnInsert": {"snapshot": snap, "record": body, "file_sha256": digest}}
        ops.setdefault(coll, []).append(UpdateOne(flt, update, upsert=True))
    inserted = 0
    for coll, batch in ops.items():
        for i in range(0, len(batch), BATCH):
            try:
                res = db[coll].bulk_write(batch[i:i + BATCH], ordered=False)
            except BulkWriteError as exc:                        # report and stop: the file is not marked stored
                raise SystemExit(f"{path.name}: bulk write failed: {exc.details.get('writeErrors', [])[:3]}")
            inserted += res.upserted_count
    # recorded last, so a file interrupted half-way is simply loaded again (upserts are idempotent)
    db.raw_file.insert_one({"_id": digest, "file_name": path.name, "source": source, "snapshot": snap,
                            "bytes": path.stat().st_size, "downloaded_utc": downloaded_utc(path, source, snap),
                            "records": n, "stored_utc": datetime.now(timezone.utc)})
    extra = f", {conflicts} GP_ID conflicts kept" if conflicts else ""
    print(f"[{source}] {path.name}: {n:,} records, {inserted:,} new documents{extra} "
          f"in {time.perf_counter() - t0:.1f}s")


def verify(db) -> int:
    """Each snapshot's element sets in MongoDB must equal its members in PostgreSQL."""
    snaps = sorted(db.raw_file.distinct("snapshot", {"source": "gp"}))
    pg = {}
    try:
        import psycopg
        with psycopg.connect(dbname=os.getenv("PGDATABASE", "orbital_sentinel")) as con:
            pg = dict(con.execute("SELECT snapshot_id, count(*) FROM snapshot_member GROUP BY 1").fetchall())
    except Exception as exc:                                     # PostgreSQL is optional for this check
        print(f"PostgreSQL not reachable ({type(exc).__name__}); showing MongoDB counts only")
    bad = 0
    for s in snaps:
        n = db.gp_raw.count_documents({"snapshots": s})
        ok = s not in pg or pg[s] == n
        bad += not ok
        print(f"snapshot {s}: gp_raw {n:,}" + (f" | PostgreSQL {pg[s]:,} {'PASS' if ok else 'FAIL'}" if s in pg else ""))
    stats = db.command("dbstats")
    print(f"documents: gp_raw {db.gp_raw.estimated_document_count():,}, cdm_raw {db.cdm_raw.estimated_document_count():,}, "
          f"boxscore_raw {db.boxscore_raw.estimated_document_count():,}, engine_raw {db.engine_raw.estimated_document_count():,}, "
          f"gp_conflict {db.gp_conflict.estimated_document_count():,}")
    print(f"data size {stats['dataSize'] / 1e6:.1f} MB, storage {stats['storageSize'] / 1e6:.1f} MB, "
          f"indexes {stats['indexSize'] / 1e6:.1f} MB")
    return 1 if bad else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Store raw Space-Track records in MongoDB.")
    ap.add_argument("--landing", type=Path, help="landing folder to load (pipeline/data/raw)")
    ap.add_argument("--dry-run", action="store_true", help="count documents per collection, do not connect")
    ap.add_argument("--verify", action="store_true", help="compare per-snapshot counts with PostgreSQL")
    a = ap.parse_args(argv)
    files = plan(a.landing) if a.landing else []
    if a.dry_run:
        gp_ids, counts = set(), {}
        for p, cls in files:
            for coll, flt, _, _ in documents(p, *cls):
                counts[coll] = counts.get(coll, 0) + 1
                if coll == "gp_raw":
                    gp_ids.add(flt["_id"])
            print(f"would load {p.name} ({cls[0]}, snapshot {cls[1]})")
        print(f"records per collection: {counts}; distinct element sets (gp_raw documents): {len(gp_ids):,}")
        return 0
    client, db = connect()
    try:
        ensure_indexes(db)
        for p, cls in files:
            load_file(db, p, cls)
        return verify(db) if (a.verify or files) else 0
    finally:
        client.close()


if __name__ == "__main__":
    sys.exit(main())
