"""Run every named query in pipeline/pg/03_validation.sql and print the results.

    python pipeline/pg/validate.py [--out pipeline/results/validation_pg.txt]

Exit code 1 if any check row has status FAIL, so the script can gate a scheduled load.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

import psycopg
from dotenv import load_dotenv

HERE = Path(__file__).resolve().parent


def queries(text: str):
    name, buf = None, []
    for line in text.splitlines():
        if line.startswith("-- name:"):
            if name and "".join(buf).strip():
                yield name, "\n".join(buf)
            name, buf = line[len("-- name:"):].strip(), []
        elif name:
            buf.append(line)
    if name and "".join(buf).strip():
        yield name, "\n".join(buf)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    load_dotenv(HERE.parent.parent / ".env")
    lines, failed = [], []
    with psycopg.connect(dbname=os.getenv("PGDATABASE", "orbital_sentinel")) as con:
        for name, sql in queries((HERE / "03_validation.sql").read_text(encoding="utf-8")):
            t0 = time.perf_counter()
            cur = con.execute(sql)
            rows, cols = cur.fetchall(), [d.name for d in cur.description]
            lines.append(f"\n== {name}  ({(time.perf_counter() - t0) * 1000:.0f} ms)")
            lines.append(" | ".join(cols))
            lines += [" | ".join("" if v is None else str(v) for v in r) for r in rows]
            # a check that returns no rows has nothing to judge; a FAIL row fails the run
            if "status" in cols and any(r[cols.index("status")] == "FAIL" for r in rows):
                failed.append(name.split()[0])
    lines.append(f"\nRESULT: {'FAIL (' + ', '.join(failed) + ')' if failed else 'all checks passed'}")
    text = "\n".join(lines)
    print(text)
    if a.out:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(text, encoding="utf-8")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
