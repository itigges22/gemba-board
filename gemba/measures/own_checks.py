"""The board's own reading of the automatic checks (CI) of a project, with no set-up.

The agent machine asks the repository host for the checks of the newest commit of the work branch and for the open
security alerts (gemba-session quality). The page "Quality" shows this reading for a project that has no feed of the
checks (feeds.py). The report has the form of that feed, with the parts that this reading knows.
"""
import json

SCHEMA = "CREATE TABLE IF NOT EXISTS own_checks(project TEXT PRIMARY KEY, report TEXT NOT NULL)"


def latest(db, project):
    """The newest reading of the project, or None."""
    db.execute(SCHEMA)
    row = db.execute("SELECT report FROM own_checks WHERE project=?", (project,)).fetchone()
    return json.loads(row["report"]) if row else None


def refresh(db, host, project, repository, branch, now):
    """Read the checks of the work branch and save them. A check can end with no new commit, so each call reads."""
    found = host.quality(repository, branch)
    alerts = found["alerts"]  # the level of each open security alert, or None when the repository has no code scanning
    security = alerts is not None and {"open_total": len(alerts), "analysis_at": now,
                                       "open_by_severity": {level: alerts.count(level) for level in sorted(set(alerts))}}
    report = {"repo": repository, "branch": branch, "observed_at": now, "runs": found["runs"], "codeql": security or None}
    db.execute(SCHEMA)
    with db:
        db.execute("INSERT INTO own_checks(project,report) VALUES(?,?) ON CONFLICT(project) DO UPDATE SET report=excluded.report",
                   (project, json.dumps(report)))
