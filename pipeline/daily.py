"""Orbital Sentinel -- the daily pipeline in one command (automated scheduling).

    python pipeline/daily.py                     # one full run now
    python pipeline/daily.py --dry-run           # print the steps, run nothing
    python pipeline/daily.py --from-landing      # no download, no engine: load + check what is already landed
    python pipeline/daily.py --print-schedule    # show the scheduler entry for this machine, register nothing
    python pipeline/daily.py --install-schedule  # register it (Windows Task Scheduler); prints a cron line elsewhere

A full run, stopping at the first step that fails (exit code 1):
    1. extract   pipeline/extract.py: GP catalog (incl. decayed), boxscore CSV, public CDMs -> landing zone
    2. engine    main.py --full: 72 h screen of today's catalog (19 km/s screening speed)
    3. land      copy the run's alerts and summary into the landing zone, named by run id
    4. postgres  pipeline/pg/load.py --landing: new files only (SHA256), one transaction each
    5. pc        pipeline/pg/pc.py --run <id>: collision probability for the new run's alerts
    6. mongo     pipeline/mongo/load_raw.py --landing: raw records (skipped if MONGODB_URI is not set)
    7. validate  pipeline/pg/validate.py: exit code 1 on any FAIL
    8. console   console.py --from-db --run <id>: rebuild the 3D console for the new run
Space-Track limits apply: GP at most once an hour, boxscore once a day after 17:00 UTC, so the
schedule runs at 18:30 UTC. Each step's output goes to logs/daily_<UTC stamp>.log.
"""
from __future__ import annotations

import argparse
import os
import platform
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RAW = ROOT / "pipeline" / "data" / "raw"
LOGS = ROOT / "logs"
TASK_NAME = "OrbitalSentinelDaily"
SCHEDULE_UTC = "18:30"          # after Space-Track's daily boxscore update (17:00 UTC)


def py(*args) -> list[str]:
    return [sys.executable, *map(str, args)]


def newest_summary(since: float) -> Path | None:
    """The engine's run summary written by this job (main.py names it run_summary_<run id>.json)."""
    paths = [p for p in LOGS.glob("run_summary_*.json") if p.stat().st_mtime >= since]
    return max(paths, key=lambda p: p.stat().st_mtime) if paths else None


class Job:
    def __init__(self, dry: bool):
        self.dry = dry
        self.stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        self.log = LOGS / f"daily_{self.stamp}.log"
        self.run_id: str | None = None

    def step(self, name: str, cmd: list[str] | None = None, fn=None) -> None:
        print(f"[{name}] " + (" ".join(cmd) if cmd else fn.__doc__.strip().splitlines()[0]))
        if self.dry:
            return
        t0 = time.perf_counter()
        if cmd:
            LOGS.mkdir(exist_ok=True)
            with self.log.open("a", encoding="utf-8") as fh:
                fh.write(f"\n===== {name}: {' '.join(cmd)}\n")
                fh.flush()
                rc = subprocess.run(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT,
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"}).returncode
            if rc:
                raise SystemExit(f"[{name}] failed (exit {rc}); see {self.log}")
        else:
            fn()
        print(f"[{name}] done in {time.perf_counter() - t0:.0f}s")

    def land(self) -> None:
        """Copy the engine's alerts and run summary into the landing zone under the run id."""
        summary = newest_summary(self.t_engine)
        if summary is None:
            raise SystemExit("[land] the engine wrote no run summary")
        self.run_id = summary.stem.removeprefix("run_summary_")
        targets = {ROOT / "conjunction_alerts.csv": RAW / f"conjunction_alerts_{self.run_id}.csv",
                   summary: RAW / f"engine_run_{self.run_id}.json"}
        for src, dst in targets.items():
            if dst.exists():
                raise SystemExit(f"[land] {dst.name} already exists")
            shutil.copy2(src, dst)
        print(f"[land] engine run {self.run_id}: {', '.join(d.name for d in targets.values())}")


def run(a) -> int:
    job = Job(a.dry_run)
    if not a.from_landing:
        job.step("extract", py("pipeline/extract.py"))
        job.t_engine = time.time()
        job.step("engine", py("main.py", "--full", "--no-progress"))
        job.step("land", fn=job.land)
    job.step("postgres", py("pipeline/pg/load.py", "--landing", "pipeline/data/raw"))
    if (ROOT / "pipeline/pg/pc.py").exists():
        job.step("pc", py("pipeline/pg/pc.py", *(["--run", job.run_id] if job.run_id else [])))
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    if os.getenv("MONGODB_URI"):
        job.step("mongo", py("pipeline/mongo/load_raw.py", "--landing", "pipeline/data/raw"))
    else:
        print("[mongo] skipped: MONGODB_URI is not set in .env")
    job.step("validate", py("pipeline/pg/validate.py", "--out", f"pipeline/results/validation_pg_{job.stamp}.txt"))
    if a.console:
        job.step("console", py("console.py", "--from-db", *(["--run", job.run_id] if job.run_id else []),
                               "--output", "console.html"))
    if not a.dry_run:
        print(f"daily run complete; log {job.log}")
    return 0


def local_time_of(utc_hhmm: str) -> str:
    """Today's local clock time for a UTC time (Task Scheduler triggers use local time)."""
    h, m = map(int, utc_hhmm.split(":"))
    now = datetime.now(timezone.utc)
    return now.replace(hour=h, minute=m, second=0, microsecond=0).astimezone().strftime("%H:%M")


def schedule_commands(at_utc: str) -> dict:
    script, exe = ROOT / "pipeline" / "daily.py", Path(sys.executable)
    at_local = local_time_of(at_utc)
    ps = (f'$a = New-ScheduledTaskAction -Execute "{exe}" -Argument \'"{script}"\' -WorkingDirectory "{ROOT}"; '
          f"$t = New-ScheduledTaskTrigger -Daily -At {at_local}; "
          # StartWhenAvailable: a run missed while the laptop was off happens at the next start-up
          "$s = New-ScheduledTaskSettingsSet -StartWhenAvailable -ExecutionTimeLimit (New-TimeSpan -Hours 2); "
          f'Register-ScheduledTask -TaskName "{TASK_NAME}" -Action $a -Trigger $t -Settings $s '
          f'-Description "Orbital Sentinel daily pipeline (download, screen, load, validate)"')
    h, m = at_utc.split(":")
    cron = f'CRON_TZ=UTC\n{int(m)} {int(h)} * * * cd "{ROOT}" && "{exe}" pipeline/daily.py >> logs/daily_cron.log 2>&1'
    return {"windows_powershell": ps, "cron": cron, "local_time": at_local,
            "remove_windows": f'Unregister-ScheduledTask -TaskName "{TASK_NAME}" -Confirm:$false'}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Run the Orbital Sentinel pipeline end to end, or schedule it.")
    ap.add_argument("--dry-run", action="store_true", help="print the steps without running them")
    ap.add_argument("--from-landing", action="store_true", help="skip download and engine; load what is landed")
    ap.add_argument("--no-console", dest="console", action="store_false", help="do not rebuild console.html")
    ap.add_argument("--at", default=SCHEDULE_UTC, help=f"schedule time in UTC, HH:MM (default {SCHEDULE_UTC})")
    ap.add_argument("--print-schedule", action="store_true", help="print the scheduler entry, register nothing")
    ap.add_argument("--install-schedule", action="store_true", help="register the daily task on this machine")
    a = ap.parse_args(argv)

    if a.print_schedule or a.install_schedule:
        cmds = schedule_commands(a.at)
        windows = platform.system() == "Windows"
        print(f"Daily at {a.at} UTC ({cmds['local_time']} local time today; Task Scheduler follows local time, "
              "so re-register after a daylight-saving change if the UTC time matters).")
        if windows:
            print("\nWindows Task Scheduler (PowerShell):\n" + cmds["windows_powershell"])
            print("\nRemove it again with:\n" + cmds["remove_windows"])
        print("\nLinux / macOS (crontab -e):\n" + cmds["cron"])
        if a.install_schedule:
            if not windows:
                print("\nAdd the cron lines above with `crontab -e`; nothing was registered.")
                return 0
            rc = subprocess.run(["powershell", "-NoProfile", "-Command", cmds["windows_powershell"]]).returncode
            print("registered" if rc == 0 else f"registration failed (exit {rc})")
            return rc
        return 0
    return run(a)


if __name__ == "__main__":
    sys.exit(main())
