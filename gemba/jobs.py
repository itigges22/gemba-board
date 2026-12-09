"""The board's scheduled jobs. `gemba serve` runs them in one background thread, so a board needs no timer service.

The board records the last run of each job in the table job_runs. A job that fails does not stop the loop: its
failure is recorded, and the job runs again at its next time.
"""
from contextlib import closing
from datetime import datetime, timezone
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from gemba.measures import feeds, own_checks, own_scan
from gemba.notices import factory_alerts
from gemba.agents import settings
from gemba.agents.autopilot import Autopilot, agent_host
from gemba.work.ledger import Ledger
from gemba.notices.notices import send_alert_pings, send_due_notices

_SCHEMA = """CREATE TABLE IF NOT EXISTS job_runs(
 job TEXT PRIMARY KEY, started_at TEXT NOT NULL, ended_at TEXT NOT NULL, result TEXT NOT NULL
)"""


def autopilot_step(data, origin):
    """Follow, message and start the agent sessions."""
    ledger = Ledger(data / "work.sqlite")
    autopilot = Autopilot(ledger, agent_host(ledger, data))
    # The Factory QA Agent is one session for the board, so it runs when one project or more has it on.
    with closing(ledger._connect()) as db:
        autopilot.qa_lead = settings.on_in_any_project(db, "qa_agent")
    autopilot.tick()


def notices_step(data, origin):
    """Send the notices that are due, and one ping for each new alert."""
    try:
        send_due_notices(data / "work.sqlite", origin)
    finally:
        send_alert_pings(data / "work.sqlite", origin)


def feeds_step(data, origin):
    """Read the quality feeds of each project in the registry file. Without the variable GEMBA_FEED_REGISTRY
    the board has no feeds, and this job does nothing."""
    registry = os.environ.get("GEMBA_FEED_REGISTRY")
    if registry:
        feeds.refresh_all(data, registry)


def code_measure_step(data, origin):
    """Measure the code of each project that has a repository (own_scan.py), and read its automatic checks
    (own_checks.py). A project whose work branch has no new commit keeps its report of the code, and the board then
    gets no files. The job also pulls the copy of the project on the
    agent machine, so that the Code page and the factory lead read the work branch as it is on GitHub."""
    ledger = Ledger(data / "work.sqlite")
    autopilot, host = Autopilot(ledger), agent_host(ledger, data)
    with closing(ledger._connect()) as db:
        projects = [row["project"] for row in db.execute("SELECT project FROM autopilot_settings")]
        for project in projects:
            repository, branch = autopilot.target(project)
            if repository:
                now = datetime.now(timezone.utc).isoformat(timespec="seconds")
                own_scan.refresh(db, host, project, repository, branch, now)
                own_checks.refresh(db, host, project, repository, branch, now)
                host.pull(repository, branch)


def commits_behind(folder):
    """How many commits of its repository the board in this folder does not have. 0 when the folder is not a git
    clone with a branch that follows the repository, for example in the Docker image."""
    def git(*words):
        return subprocess.run(["git", "-C", str(folder), *words], capture_output=True, text=True, timeout=120)
    if git("rev-parse", "@{upstream}").returncode != 0:
        return 0
    fetched = git("fetch", "-q")
    if fetched.returncode != 0:
        raise RuntimeError(f"git fetch failed: {fetched.stderr.strip()}")
    return int(git("rev-list", "--count", "HEAD..@{upstream}").stdout)


def update_check_step(data, origin, folder=Path(sys.prefix).parent):
    """Record if a newer version of the board exists. The header of each page then tells the operator."""
    (data / "update-waits").write_text(str(commits_behind(folder)))


def update_waits(data):
    """True when the last update check found a newer version of the board."""
    record = data / "update-waits"
    return record.exists() and record.read_text() != "0"


# (name, seconds between two starts, function)
JOBS = (("autopilot", 60, autopilot_step), ("notices", 300, notices_step), ("feeds", 300, feeds_step),
        ("code measure", 300, code_measure_step), ("update check", 3600, update_check_step))


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def run_job(data, origin, name, step):
    """Run one job one time and record how it ended: "ok", or the kind and text of the failure. A failure opens
    one alert of the factory."""
    started = _now()
    try:
        step(data, origin)
        result = "ok"
    except (Exception, SystemExit) as problem:  # a failed job must not stop the other jobs
        result = f"failed: {type(problem).__name__}: {problem}"[:500]
    with closing(Ledger(data / "work.sqlite")._connect()) as db, db:
        db.execute(_SCHEMA)
        db.execute("INSERT INTO job_runs VALUES(?,?,?,?) ON CONFLICT(job) DO UPDATE SET started_at=excluded.started_at,"
                   "ended_at=excluded.ended_at,result=excluded.result", (name, started, _now(), result))
        # One alert for a job that fails, so that the owner sees it. The alert closes when the job works again.
        db.executescript(factory_alerts.SCHEMA)
        if result == "ok":
            factory_alerts.close_alert(db, f"job/{name}")
        else:
            factory_alerts.open_alert(db, f"job/{name}", f"The scheduled job {name} {result}. The board tries the job "
                                                        "again at its next time. This alert closes by itself.")
    return result


def last_runs(db):
    """The last run of each job: job, started_at, ended_at and result. A job that did not run yet has no row."""
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='job_runs'").fetchone():
        return []
    return [dict(row) for row in db.execute("SELECT job,started_at,ended_at,result FROM job_runs ORDER BY job")]


def run_until(stop, data, origin, jobs=JOBS, clock=time.monotonic):
    """Run each job when its time comes, until `stop` is set. Each job runs one time at the start."""
    due = {name: clock() for name, _, _ in jobs}
    while not stop.is_set():
        for name, seconds, step in jobs:
            if clock() >= due[name]:
                due[name] = clock() + seconds
                run_job(data, origin, name, step)
        stop.wait(1)


def start(data, origin):
    """Start the jobs in a background thread. Returns the event that stops them."""
    stop = threading.Event()
    threading.Thread(target=run_until, args=(stop, data, origin), name="gemba-jobs", daemon=True).start()
    return stop
