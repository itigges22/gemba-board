from contextlib import closing
import sqlite3

from gemba.measures import own_checks
from gemba.pages import quality_page


class AgentMachine:
    """Stands for the machine that runs the agents: what gemba-session quality prints."""

    def __init__(self, alerts):
        self.alerts = alerts

    def quality(self, repository, branch):
        return {"runs": [{"name": "tests", "conclusion": "success"}, {"name": "lint", "conclusion": "failure"}],
                "alerts": self.alerts}


def reading(tmp_path, alerts):
    with closing(sqlite3.connect(tmp_path / "board.sqlite")) as db:
        db.row_factory = sqlite3.Row
        own_checks.refresh(db, AgentMachine(alerts), "main", "octocat/hello", "dev", "2026-12-08T10:00:00+00:00")
        return own_checks.latest(db, "main")


def test_the_reading_gives_the_quality_page_its_checks_and_its_security_alerts(tmp_path):
    report = reading(tmp_path, ["high", "high", "medium"])

    assert (report["repo"], report["branch"], report["observed_at"]) == ("octocat/hello", "dev", "2026-12-08T10:00:00+00:00")
    assert report["codeql"]["open_by_severity"] == {"high": 2, "medium": 1}
    status, tone, tiles = quality_page.top(report, None)
    assert status == "Needs attention: 1 automatic check fails, 3 security alerts are open."
    assert [(tile["label"], tile["value"]) for tile in tiles] == [("Automatic checks that pass", "1 of 2"),
                                                                 ("Open security alerts", "3")]


def test_a_repository_with_no_code_scanning_has_no_number_of_alerts(tmp_path):
    report = reading(tmp_path, None)

    assert report["codeql"] is None
    assert quality_page.top(report, None)[2][1]["value"] == "Unknown"
