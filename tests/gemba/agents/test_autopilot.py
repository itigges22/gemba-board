"""The autopilot plans, builds and reviews items on its own, asks the owner only when it must, and delivers the owner's answers."""
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
import importlib.util
import json
import os
import runpy
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

import pytest
from fastapi.testclient import TestClient

from gemba.agents import autopilot as autopilot_module, factory_qa, model_choice, settings
from gemba.agents.autopilot import (ANSWER_SECONDS, ASK_FOR_PLAN, ASK_FOR_REPORT, AT_LIMIT, NO_ANSWER, NOT_MERGED, NUDGE, PLAN_NEEDS_OWNER, PUBLISH_PATIENCE, QUIET_SECONDS, REPORT_RESTART, REPORT_SECONDS, RESTART, RETRY_SECONDS, NOT_CLEAR_AGAIN, SEND_BACK, SEND_BACK_NOT_CLEAR, STALLED, WAIT_OVER, Autopilot, HostError, named_waits, readings, request_text)
from gemba.accounts.access import password_hash
from gemba.work.ledger import PLAN_FIELDS, Ledger, LedgerConflict
from gemba.pages.web import create_app
from gemba.work.workflow_v2 import Workflow

PLAN = dict.fromkeys(PLAN_FIELDS, "Fixture plan")
# The defaults of the settings department_short_minutes, department_idle_hours and size_declined_days (settings.py).
SHORT_SECONDS, IDLE_SECONDS, DECLINED_SECONDS = 60 * 60, 24 * 3600, 7 * 86400
# The request that the owner gets when three reviews asked for changes.
REVIEW_LIMIT_REQUEST = ("Choose what the agent does next: 3 checks of its work asked for changes. Recommended: press Mark "
                        "done. The agent then gets the findings of the last check and corrects them, and a new check "
                        "follows. To give the agent other instructions, or to close the item, open the item.")


class FakeHost:
    """The agent container: live tmux sessions with their last activity, and the reports the plugin wrote."""

    def __init__(self):
        self.now = 10_000.0
        self.activity = {}
        self.reports = {}
        self.prompts = {}
        self.targets = {}  # where each session was started: (repository, work branch)
        self.models = {}  # the (model, effort) that each session was started with
        self.screens = {}  # the end of the screen of a session, when a test sets one
        self.calls = []
        self.publish_error = None
        self.no_commits = False  # the build's branch has no commits beyond dev
        self.merge_error = None  # why gemba-session merge-pr refuses a reviewed pull request
        self.prs = {}  # a published build's pull request, as gemba-session pr-state prints it
        self.usage_report = {"claude": None, "codex": None, "agy": None}  # what gemba-session usage prints
        self.tools_report = {}  # what gemba-session tools prints
        self.tokens_report = {}  # what gemba-session tokens prints
        self.update_fails = set()  # the tools whose update command fails
        self.pull_requests = {"open": [], "published": []}  # what gemba-session open-prs prints
        self.lead_reports = []  # the factory QA lead's log of reports, as gemba-session report-log prints it

    def list(self):
        return self.now, dict(self.activity)

    def start(self, name, tool, prompt, repository, branch, model=None, effort=None):
        self.calls.append(("start", name, tool))
        self.prompts[name] = prompt
        self.targets[name] = (repository, branch)
        self.models[name] = (model, effort)
        self.activity[name] = self.now
        self.reports.pop(name, None)  # gemba-session start removes the previous run's report

    def tail(self, name):
        return self.screens.get(name, f"screen of {name}")

    def result(self, name):
        return self.reports.get(name)

    def send(self, name, text):
        self.calls.append(("send", name, text))

    def resume(self, name, tool, text):
        self.calls.append(("resume", name, text))
        self.activity[name] = self.now

    def stop(self, name):
        self.calls.append(("stop", name))
        self.activity.pop(name, None)

    def close(self, name):
        self.calls.append(("close", name))
        self.activity.pop(name, None)

    def publish(self, name):
        self.calls.append(("publish", name))
        if self.publish_error:
            raise HostError(self.publish_error)
        if self.no_commits:
            return "none"
        url = f"https://github.com/example/project/pull/{name[3:]}"
        self.prs[name] = dict(url=url, state="OPEN", mergeable="MERGEABLE", isInMergeQueue=False, checks="PENDING")
        return url

    def pr_state(self, name):
        return self.prs[name]

    def enqueue(self, name):
        self.calls.append(("enqueue", name))
        self.prs[name]["isInMergeQueue"] = True

    def merge_pr(self, repository, number, commit):
        self.calls.append(("merge-pr", repository, number, commit))
        if self.merge_error:
            raise HostError(self.merge_error)

    def close_pr(self, name):
        self.calls.append(("close-pr", name))
        if name in self.prs and self.prs[name]["state"] == "OPEN":
            self.prs[name]["state"] = "CLOSED"

    def restart_checks(self, name):
        self.calls.append(("restart-checks", name))

    def usage(self):
        return self.usage_report

    def tools(self):
        return self.tools_report

    def tokens(self):
        return self.tokens_report

    def update(self, tool):
        self.calls.append(("update", tool))
        if tool in self.update_fails:
            raise HostError("npm error code EACCES")
        self.tools_report[tool]["version"] += " new"

    def report_log(self, name):
        return list(self.lead_reports)

    def open_prs(self, repository):
        self.pull_requests_read_from = repository
        return self.pull_requests


def open_agent_actions(ledger):
    return [(a["work_id"], a["owner"], a["body"]) for a in ledger.list_actions("P") if a["kind"] == "agent" and a["state"] == "open"]


# A request of an agent to the owner in the board's form (the report tool's `request`).
REQUEST = {"decision": "Which of the two test machines must run the slow tests?",
           "background": "The slow tests take two hours, and each machine can run them.",
           "mark_done": "I use the second machine.",
           "reply": "Name the machine, and I use it.",
           "recommendation": "The second machine, because it is free at night."}


def report_two_times(autopilot, host, name, report):
    """The board sends the first report that asks for the owner back to the agent, and gives the second one to the owner."""
    host.reports[name] = {**report, "at": host.now}
    autopilot.tick()
    host.now += 1
    host.reports[name] = {**report, "at": host.now}
    autopilot.tick()


# The end of the alert for a tool that did not work.
TOOL_HELD = ("The board gives its work to the other tools and tries this tool again each day. When the tool is signed out, "
             "sign in on the computer where the agents run. This alert closes by itself when a session of this tool reports.")


def open_alerts(autopilot):
    return [a["text"] for a in autopilot.alerts() if a["closed_at"] is None]


def pending_pings(ledger):
    with closing(ledger._connect()) as db:
        return db.execute("SELECT count(*) FROM outbox WHERE state='pending'").fetchone()[0]


def test_a_ready_item_is_built_then_reviewed_by_the_other_tool_and_closed_without_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    assert host.calls == [("start", build, "claude")]
    assert "The test passes 20 times" in host.prompts[build] and "Fixture plan" in host.prompts[build]
    assert ledger.get_work("P", item["id"])["state"] == "active"

    host.reports[build] = {"status": "done", "summary": "Commit abc; ran the test 20 times", "at": host.now}
    autopilot.tick()
    assert host.calls[1:] == [("stop", build), ("start", review, "codex")]  # the build gives back its memory
    assert "Commit abc; ran the test 20 times" in host.prompts[review] and "The test passes 20 times" in host.prompts[review]

    host.reports[review] = {"status": "done", "summary": "Every criterion met; 20 runs pass", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-2:] == [("close", review), ("publish", build)]
    assert ledger.get_work("P", item["id"])["state"] == "active"  # published, but not merged yet

    autopilot.tick()
    assert host.calls[-1] == ("publish", build)  # its checks still run, so it is not queued yet

    host.prs[build]["checks"] = "SUCCESS"
    autopilot.tick()
    assert host.calls[-1] == ("enqueue", build) and ledger.get_work("P", item["id"])["state"] == "active"

    autopilot.tick()
    assert host.calls[-1] == ("enqueue", build)  # it waits in the queue

    host.prs[build]["state"] = "MERGED"
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "done"
    done = ledger.events("P", item["id"])[-1]["payload"]["reason"]
    assert done.startswith(f"Merged as https://github.com/example/project/pull/{item['id']}. Built by ")
    assert [(s["purpose"], s["state"]) for s in autopilot.sessions("P", item["id"])] == [("review", "closed"), ("build", "closed")]
    assert host.calls[-1] == ("close", build)  # the work is in dev, so its worktree gives back its disk
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0


def test_the_autopilot_gives_open_requests_their_roadmap_days_and_keeps_the_days_that_a_person_set(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    second = ledger.capture("P", "riley", "c2", "Second", detail=f"Waits for board items: GF-{first['id']}.")
    fixed = ledger.capture("P", "riley", "c3", "Fixed by a person")
    ledger.schedule("P", "riley", "d1", fixed["id"], 0, "2026-01-05", "2026-01-09")
    autopilot = Autopilot(ledger, FakeHost())
    autopilot.save_settings("P", "riley", "s1", True, 1)

    autopilot.plan_roadmap("P", date(2026, 12, 1))

    # No request is completed yet, so a pull request counts as one day, and a request without a size as three.
    # The request that a person fixed is the first in the roadmap's order, so it takes the one agent first.
    dates = ledger.work_dates("P")
    assert (dates[fixed["id"]]["start"], dates[fixed["id"]]["target"]) == ("2026-01-05", "2026-01-09")
    assert (dates[first["id"]]["start"], dates[first["id"]]["target"]) == ("2026-12-04", "2026-12-07")
    assert (dates[second["id"]]["start"], dates[second["id"]]["target"]) == ("2026-12-07", "2026-12-10")

    # With two agents the work ends sooner. The first days stay in the history.
    autopilot.save_settings("P", "riley", "s2", True, 2)
    autopilot.plan_roadmap("P", date(2026, 12, 1))
    dates = ledger.work_dates("P")
    assert (dates[first["id"]]["start"], dates[first["id"]]["target"]) == ("2026-12-01", "2026-12-04")
    assert (dates[second["id"]]["start"], dates[second["id"]]["target"]) == ("2026-12-04", "2026-12-07")
    assert ledger.first_plans("P")[second["id"]] == {"start": "2026-12-07", "target": "2026-12-10"}


def test_each_request_has_roadmap_days_from_its_creation_also_a_deferred_one_and_one_that_waits_for_it(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    until = datetime.now(timezone.utc).date() + timedelta(days=20)
    deferred = ledger.capture("P", "riley", "c1", "Set aside")
    ledger.transition("P", "riley", "t1", deferred["id"], 1, "deferred", reason="Later", until=until.isoformat())
    waiting = ledger.capture("P", "riley", "c2", "Waits", detail=f"Waits for board items: GF-{deferred['id']}.")
    free = ledger.capture("P", "riley", "c3", "Free")
    declined = ledger.capture("P", "riley", "c4", "Not needed")
    ledger.transition("P", "riley", "t2", declined["id"], 1, "declined", reason="Not needed")
    autopilot = Autopilot(ledger, FakeHost())
    autopilot.save_settings("P", "riley", "s1", True, 1)

    # Before a plan, each request has the day of its creation, with version 0: nobody set the days.
    created = ledger.work_dates("P")
    assert {created[w["id"]]["version"] for w in (deferred, waiting, free)} == {0}
    assert created[free["id"]]["start"] == created[free["id"]]["target"] == free["created_at"][:10]

    autopilot.plan_roadmap("P", date(2026, 12, 1))

    # One agent, three days for each request. The free request is first. The request that waits for the deferred one
    # goes after it. The deferred request starts on the day it comes back.
    dates = ledger.work_dates("P")
    assert (dates[free["id"]]["start"], dates[free["id"]]["target"]) == ("2026-12-01", "2026-12-04")
    assert (dates[waiting["id"]]["start"], dates[waiting["id"]]["target"]) == ("2026-12-04", "2026-12-07")
    assert (dates[deferred["id"]]["start"], dates[deferred["id"]]["target"]) == (
        until.isoformat(), (until + timedelta(days=3)).isoformat())


def test_a_merged_item_whose_build_reported_that_its_goal_is_not_reached_is_planned_again_and_holds_the_items_that_wait_for_it(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    gate = ledger.capture("P", "riley", "c1", "Gate report")
    ledger.transition("P", "riley", "r1", gate["id"], 1, "ready", owner="riley", acceptance="Each line is checked", plan=PLAN)
    after = ledger.capture("P", "riley", "c2", "The next phase", detail=f"Waits for board items: GF-{gate['id']}.")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{gate['id']}", f"gf-{gate['id']}-review"
    url = f"https://github.com/example/project/pull/{gate['id']}"

    host.reports[build] = {"status": "done", "summary": "The gate failed: line 2 is not true.", "goal": "not reached",
                           "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "The report is correct", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[build].update(checks="SUCCESS")
    autopilot.tick()
    host.prs[build].update(state="MERGED")
    autopilot.tick()
    autopilot.tick()

    assert ledger.get_work("P", gate["id"])["state"] == "needs_triage"
    assert open_alerts(autopilot) == [
        f"P: GF-{gate['id']}: {url} merged, but its agent reported that the goal of the item is not reached: "
        "The gate failed: line 2 is not true. The item is back in New requests: the agents plan the rest of the "
        "work. No step from you is necessary."]
    # A new plan session reads what the merge did not do.
    assert f"{url} merged, but the goal of the item is not reached. The build's last report: The gate failed" in (
        host.prompts[f"gf-{gate['id']}-plan"])
    assert not any(call[1].startswith(f"gf-{after['id']}") for call in host.calls)  # the next phase got no session

    # The alert stays open while the item is not finished, because the goal is still not reached.
    ledger.transition("P", "riley", "b1", gate["id"], ledger.get_work("P", gate["id"])["version"], "deferred",
                      reason="Later", until=(datetime.now(timezone.utc).date() + timedelta(days=20)).isoformat())
    autopilot.tick()
    assert len(open_alerts(autopilot)) == 1

    # The alert closes when the item is finished. Here the owner declines the item.
    ledger.transition("P", "riley", "d1", gate["id"], ledger.get_work("P", gate["id"])["version"], "declined",
                      reason="Not needed")
    autopilot.tick()
    assert open_alerts(autopilot) == []


def test_a_pull_request_that_does_not_merge_goes_back_to_the_build_each_time_and_the_third_time_gives_an_alert(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    url = f"https://github.com/example/project/pull/{item['id']}"

    queued_then_dropped = [dict(checks="SUCCESS"), dict(isInMergeQueue=False)]
    for failures, why in [([dict(checks="FAILURE")], "a check failed"),
                          (queued_then_dropped, "the merge queue took it out"),
                          ([dict(state="CLOSED")], "it was closed without a merge")]:
        host.now += 1
        host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
        autopilot.tick()  # the build is reviewed
        host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
        autopilot.tick()  # and published
        assert host.calls[-1] == ("publish", build)
        for failure in failures:
            host.prs[build].update(failure)
            autopilot.tick()
        assert host.calls[-1][:2] == ("resume", build) and f"{url} did not merge: {why}." in host.calls[-1][2]
        assert ledger.get_work("P", item["id"])["state"] == "active" and open_agent_actions(ledger) == []

    # The third time does not wait for the owner: the build has the pull request again, and the owner gets an alert.
    assert open_alerts(autopilot) == [
        f"P: GF-{item['id']}: {url} did not merge after 3 approved reviews (it was closed without a merge). "
        "The board sent it back to its agent again. No step from you is necessary."]

    host.now += 1
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[build].update(state="MERGED")
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "done"
    assert open_agent_actions(ledger) == [] and open_alerts(autopilot) == []


def test_a_pull_request_that_does_not_merge_after_five_approved_reviews_stops_and_waits_for_a_reply(tmp_path):
    # Without a stop, an agent that cannot correct the fault is sent back without end and uses up the plan of its tool.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    url = f"https://github.com/example/project/pull/{item['id']}"

    for approved_reviews in (1, 2, 3, 4, 5):
        host.now += 1
        host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
        autopilot.tick()  # the build is reviewed
        host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
        autopilot.tick()  # and published
        assert host.calls[-1] == ("publish", build)
        host.prs[build].update(checks="FAILURE")
        autopilot.tick()
        if approved_reviews < 5:
            assert host.calls[-1][:2] == ("resume", build)

    assert host.calls[-1] == ("publish", build)  # the fifth time, the build is not sent back
    stopped = next(s for s in autopilot.sessions("P", item["id"]) if s["purpose"] == "build")
    assert (stopped["state"], stopped["reason"]) == ("finished", NOT_MERGED)
    assert open_agent_actions(ledger) == []
    assert open_alerts(autopilot) == [
        f"P: GF-{item['id']}: {url} did not merge after 5 approved reviews (a check failed). The board stopped the work "
        "on this item, so that the agent does not use up the plan of its tool. Other work goes on. To start it again, "
        "reply to the session on the item page."]

    # The owner's reply starts the build again.
    autopilot.ask("P", item["id"], "riley", "a1", "reply", "The check is repaired on dev. Merge dev into your branch.")
    autopilot.tick()
    assert host.calls[-1][:2] == ("resume", build)
    assert next(s for s in autopilot.sessions("P", item["id"]) if s["purpose"] == "build")["state"] == "working"


def test_a_finished_build_gets_its_review_before_a_pull_request_that_did_not_merge_goes_back(tmp_path):
    # Live on 2026-11-10: each freed slot went to a build sent back from dev's merge queue, so 17 builds waited for reviews.
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    second = ledger.capture("P", "riley", "c2", "Rename the proxy module")
    for key, item in (("r1", first), ("r2", second)):
        ledger.transition("P", "riley", key, item["id"], 1, "ready", owner="riley", acceptance="Tests pass", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    first_build, second_build = f"gf-{first['id']}", f"gf-{second['id']}"
    autopilot.tick()
    host.reports[first_build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[f"{first_build}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-2:] == [("publish", first_build), ("start", second_build, "claude")]

    host.prs[first_build]["checks"] = "FAILURE"
    host.reports[second_build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    assert host.calls[-2:] == [("stop", second_build), ("start", f"{second_build}-review", "codex")]

    host.reports[f"{second_build}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-1][:2] == ("resume", first_build) and "did not merge: a check failed." in host.calls[-1][2]


def test_a_build_published_before_the_board_followed_merges_is_queued_and_its_item_reopened_until_it_merges(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    # What the board did before 2026-11-09: it closed the build and the item when it opened the pull request.
    with closing(ledger._connect()) as db, db:
        db.execute("UPDATE agent_sessions SET state='closed',reason='Approved by the review' WHERE name=?", (build,))
    autopilot._move_work("P", item["id"], "active", "done", "Published as the pull request")

    autopilot.tick()  # the build is published again, which pushes nothing new and finds its pull request
    assert host.calls[-1] == ("publish", build)
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "active"
    assert ledger.events("P", item["id"])[-1]["payload"]["reason"] == f"Not merged yet: {host.prs[build]['url']}"

    host.prs[build]["state"] = "MERGED"
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "done"
    assert [(s["purpose"], s["reason"]) for s in autopilot.sessions("P", item["id"])] == [("review", "Approved"), ("build", "Merged")]


def test_an_approved_build_that_changed_no_code_closes_its_item_without_a_pull_request(tmp_path):
    # Live on 2026-11-11: GF-10 was a reply on a contributor's pull request, and its publish failed each minute.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Answer the contributor on pull request #1001")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The reply is posted", plan=PLAN)
    host = FakeHost()
    host.no_commits = True
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    host.reports[build] = {"status": "done", "summary": "Posted the reply", "at": host.now}
    autopilot.tick()

    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-2:] == [("close", review), ("publish", build)]
    assert ledger.get_work("P", item["id"])["state"] == "done"
    assert sorted((s["purpose"], s["state"], s["reason"]) for s in autopilot.sessions("P", item["id"])) == [
        ("build", "closed", "Approved: no code change to publish"), ("review", "closed", "Approved")]
    assert open_agent_actions(ledger) == []

    autopilot.tick()
    assert host.calls.count(("publish", build)) == 1  # not tried again


def test_an_approved_branch_that_cannot_be_published_is_retried_and_is_a_factory_alert_after_30_minutes(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.publish_error = ("gh: not posted. It has a heading.\n"
                          "The branch is on GitHub, but its pull request was not opened or updated.")

    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-2:] == [("close", review), ("publish", build)]
    assert ledger.get_work("P", item["id"])["state"] == "active"
    assert sorted((s["purpose"], s["state"]) for s in autopilot.sessions("P", item["id"])) == [("build", "finished"), ("review", "closed")]
    assert open_agent_actions(ledger) == []  # a retry is not a request

    autopilot.tick()
    assert host.calls[-2:] == [("publish", build), ("publish", build)]  # tried again, and no new review
    assert open_agent_actions(ledger) == [] and ledger.get_work("P", item["id"])["state"] == "active"

    host.now += PUBLISH_PATIENCE
    autopilot.tick()
    autopilot.tick()
    # A fault of the factory is an alert, not a request for the owner: the owner has no decision to make.
    assert open_agent_actions(ledger) == []
    assert open_alerts(autopilot) == [f"P: GF-{item['id']}: the publication of the approved work failed for 30 minutes "
                                      "(gh: not posted. It has a heading. The branch is on GitHub, but its pull request "
                                      "was not opened or updated.). The board keeps trying, and other work goes on."]

    host.publish_error = None  # say, GitHub login fixed
    autopilot.tick()
    assert host.calls[-1] == ("publish", build) and open_alerts(autopilot) == []
    assert [s["reason"] for s in autopilot.sessions("P", item["id"])] == ["Published: waits for its checks", "Approved"]


def test_review_findings_go_back_to_the_build_and_the_third_round_goes_to_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"

    for finding in ("Finding 1", "Finding 2"):
        host.now += 1
        host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
        autopilot.tick()
        assert host.calls[-1] == ("start", review, "codex")
        host.reports[review] = {"status": "done", "summary": finding, "verdict": "changes", "at": host.now}
        autopilot.tick()
        assert host.calls[-2] == ("close", review)
        assert host.calls[-1][:2] == ("resume", build) and finding in host.calls[-1][2]
        assert autopilot.sessions("P", item["id"])[0]["state"] == "working"
        assert open_agent_actions(ledger) == []

    host.now += 1
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "Finding 3", "verdict": "changes", "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("close", review)
    assert autopilot.sessions("P", item["id"])[0]["state"] == "finished"
    assert open_agent_actions(ledger) == [(item["id"], "riley", REVIEW_LIMIT_REQUEST)]
    autopilot.tick()
    assert host.calls[-1] == ("close", review)  # no fourth review starts

    autopilot.ask("P", item["id"], "riley", "a1", "accept")
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "done"
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0


def test_closing_a_published_item_without_publishing_also_closes_its_pull_request(tmp_path):
    # GF-343, 2026-12-01: the owner closed an item whose pull request an earlier publish had opened. The pull request
    # stayed open with no session that followed it, and the build of GF-363 waited for it by itself.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.prs[build]["state"] == "OPEN"

    autopilot.ask("P", item["id"], "riley", "a1", "accept")
    autopilot.tick()

    assert ("close-pr", build) in host.calls and host.prs[build]["state"] == "CLOSED"
    assert ledger.get_work("P", item["id"])["state"] == "done"


def test_stop_ends_the_review_and_the_build_and_returns_the_item_to_triage(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()

    autopilot.ask("P", item["id"], "riley", "x1", "stop")
    autopilot.tick()
    assert ("close", review) in host.calls and host.calls.count(("stop", build)) == 2
    assert [s["state"] for s in autopilot.sessions("P", item["id"])] == ["stopped", "stopped"]
    assert ledger.get_work("P", item["id"])["state"] == "needs_triage"


def test_a_stopped_plan_stays_in_my_actions_and_mark_done_plans_the_item_again(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Speed up the build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"
    assert host.calls == [("start", plan, "claude")]

    autopilot.ask("P", item["id"], "riley", "x1", "stop")
    autopilot.tick()
    autopilot.tick()
    assert open_agent_actions(ledger) == [(item["id"], "riley", autopilot_module.STOPPED_ACTION.format(id=item["id"]))]
    assert host.calls.count(("start", plan, "claude")) == 1  # the stop holds

    action = next(a for a in ledger.list_actions("P") if a["state"] == "open")
    autopilot.close("P", item["id"], action["id"], "riley", "d1", action["version"])
    autopilot.tick()
    assert host.calls.count(("start", plan, "claude")) == 2


def test_set_aside_items_come_back_a_few_at_a_time_and_a_group_waits_for_its_parts(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    later = ledger.capture("P", "riley", "c0", "Update the fonts")
    until = (datetime.now(timezone.utc).date() + timedelta(days=10)).isoformat()
    ledger.transition("P", "riley", "t0", later["id"], 1, "deferred", reason="After the release", until=until)
    group = ledger.capture("P", "riley", "c1", "Phase 1", detail="GitHub issue: https://github.com/acme/shop/issues/86")
    part = ledger.capture("P", "riley", "c2", "Phase 1, part 1", detail="Part of #86.")
    old = [ledger.capture("P", "riley", f"c{n + 3}", f"Old request {n}") for n in range(4)]
    with closing(sqlite3.connect(tmp_path / "work.sqlite")) as db, db:  # "parked" is a state of old history only
        db.executemany("UPDATE work SET state='parked' WHERE id=?", [(w["id"],) for w in [group, *old]])
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()  # the plan of the part waits, so nothing comes back
    assert [ledger.get_work("P", w["id"])["state"] for w in [group, *old]] == ["parked"] * 5

    autopilot.tick()  # the part's plan runs: the group and two old items come back
    states = [ledger.get_work("P", w["id"])["state"] for w in [group, *old]]
    assert states == ["needs_triage", "needs_triage", "needs_triage", "parked", "parked"]
    assert group["id"] in autopilot._waiting_items("P")
    assert ledger.events("P", group["id"])[-1]["payload"]["reason"].endswith(f"waits for them (GF-{part['id']})")
    assert ledger.messages("P", group["id"]) == []
    body = ledger.messages("P", old[0]["id"])[0]["body"]
    assert body.startswith("This item was set aside with no next step (parked)")

    autopilot.tick()  # a plan waits again, so no more old items come back
    assert ledger.get_work("P", old[2]["id"])["state"] == "parked"

    assert ledger.get_work("P", later["id"])["state"] == "deferred"
    autopilot._bring_back("P", date.fromisoformat(until))
    assert ledger.get_work("P", later["id"])["state"] == "needs_triage"
    assert ledger.events("P", later["id"])[-1]["payload"]["reason"] == f"The date of the deferral came: {until}"


def test_a_plan_that_needs_no_product_decision_is_approved_and_built_without_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Speed up the build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan, build = f"gf-{item['id']}-plan", f"gf-{item['id']}"

    host.reports[plan] = {"status": "done", "summary": "Cache the wheels", "at": host.now,
                          "plan": {**PLAN, "recommendation": "ready", "repository": "P", "product_question": "",
                                   "acceptance": "The build takes under a minute"}}
    autopilot.tick()
    work = ledger.get_work("P", item["id"])
    assert (work["state"], work["owner"], work["acceptance"]) == ("active", "riley", "The build takes under a minute")
    assert ledger.plan("P", item["id"]) == PLAN
    assert host.calls[1:] == [("stop", plan), ("start", build, "claude")]
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0

    autopilot.tick()
    assert ("close", plan) in host.calls  # the item left triage, so its plan checkout goes


def test_a_build_waits_for_the_items_that_its_plan_names_in_dependencies(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Move the handlers")
    first = ledger.capture("P", "riley", "c2", "Move the router")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"

    host.reports[plan] = {"status": "done", "summary": "Move them after the router", "at": host.now,
                          "plan": {**PLAN, "dependencies": f"Waits for board items: GF-{first['id']}.\nIt moves the router first.",
                                   "recommendation": "ready", "repository": "P", "product_question": "",
                                   "acceptance": "The handlers live in proxy/handlers"}}
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "ready"
    assert ("start", f"gf-{item['id']}", "claude") not in host.calls
    assert host.calls[-1] == ("start", f"gf-{first['id']}-plan", "claude")

    done = ledger.get_work("P", first["id"])
    ledger.transition("P", "riley", "t1", first["id"], done["version"], "declined", reason="Not needed")
    autopilot.tick()
    autopilot.tick()
    assert ("start", f"gf-{item['id']}", "claude") in host.calls


def test_a_plan_that_names_an_item_outside_its_marked_line_does_not_make_the_build_wait(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Move the handlers")
    first = ledger.capture("P", "riley", "c2", "Move the router")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    plan, build = f"gf-{item['id']}-plan", f"gf-{item['id']}"

    host.reports[plan] = {"status": "done", "summary": "Move them after the router", "at": host.now,
                          "plan": {**PLAN, "dependencies": f"GF-{first['id']} is separate.",
                                   "recommendation": "ready", "repository": "P", "product_question": "",
                                   "acceptance": "The handlers live in proxy/handlers"}}
    autopilot.tick()
    assert ledger.get_work("P", first["id"])["state"] == "needs_triage"  # the router is still unfinished
    assert ("start", build, "claude") in host.calls


def test_the_dependency_marker_reads_the_list_forms_and_ignores_background():
    assert named_waits("Waits for board items: GF-12.") == [12]
    assert named_waits("Waits for board items: GF-12, GF-15.") == [12, 15]
    assert named_waits("Waits for board items: GF-12 and GF-15.") == [12, 15]
    assert named_waits("Waits for board items: GF-12, and GF-15.") == [12, 15]
    assert named_waits("Waits for board items: GF-12 & GF-15.") == [12, 15]
    assert named_waits("Waits for board items: GF-12; GF-15.") == [12, 15]
    assert named_waits("Waits for board items: GF-12. GF-12 is done. GF-6 and GF-7 do not block.") == [12]
    assert named_waits("GF-12 is background.") == []


def test_a_plan_that_names_a_background_item_later_on_the_marked_line_does_not_make_the_build_wait(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Move the handlers")
    runner = ledger.capture("P", "riley", "c2", "Add the test runner")
    browser = ledger.capture("P", "riley", "c3", "Add browser tests")
    settled = ledger.get_work("P", runner["id"])
    ledger.transition("P", "riley", "r1", runner["id"], settled["version"], "declined", reason="Not needed")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    plan, build = f"gf-{item['id']}-plan", f"gf-{item['id']}"

    host.reports[plan] = {"status": "done", "summary": "Move them after the runner", "at": host.now,
                          "plan": {**PLAN, "dependencies": f"Waits for board items: GF-{runner['id']}. "
                                                            f"GF-{runner['id']} is done. GF-{browser['id']} is separate "
                                                            "and does not block this item.",
                                   "recommendation": "ready", "repository": "P", "product_question": "",
                                   "acceptance": "The handlers live in proxy/handlers"}}
    autopilot.tick()
    assert ("start", build, "claude") in host.calls


def test_an_item_whose_text_names_the_items_that_it_waits_for_starts_only_after_each_one_is_done(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    gate = ledger.capture("P", "riley", "c1", "The gate report")
    ledger.transition("P", "riley", "r1", gate["id"], 1, "ready", owner="riley", acceptance="Tests pass", plan=PLAN)
    later = ledger.capture("P", "riley", "c2", "Work of the next phase",
                           detail=f"Waits for board items: GF-{gate['id']}.\n\nBuild the next phase.")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    build, review = f"gf-{gate['id']}", f"gf-{gate['id']}-review"

    autopilot.tick()
    assert host.calls == [("start", build, "claude")]  # two sessions are free, but the later item gets no plan session

    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert autopilot.queue("P") == []  # the gate is approved but not merged, so it is not done

    host.prs[build].update(state="MERGED")
    autopilot.tick()
    assert ledger.get_work("P", gate["id"])["state"] == "done"
    assert host.calls[-1] == ("start", f"gf-{later['id']}-plan", "claude")


def test_two_items_that_name_each_other_as_dependencies_do_not_wait_for_ever(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    one = ledger.capture("P", "riley", "c1", "One")
    two = ledger.capture("P", "riley", "c2", "Two")
    autopilot = Autopilot(ledger, FakeHost())

    assert autopilot._add_blockers("P", one["id"], [two["id"]]) == [two["id"]]
    assert autopilot._add_blockers("P", two["id"], [one["id"]]) == []
    assert autopilot._waiting_items("P") == {one["id"]}


def test_the_last_free_slot_goes_to_a_plan_when_builds_would_take_all_slots(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in (1, 2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="Tests pass", plan=PLAN)
    new = ledger.capture("P", "riley", "c3", "Plan me")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    started = [call[1] for call in host.calls if call[0] == "start"]
    assert started == [f"gf-{builds[0]['id']}", f"gf-{new['id']}-plan"]


def test_a_plan_with_a_product_question_goes_back_to_the_agent_once_then_waits_for_the_owner_in_triage(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Export the board")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"

    report = {"status": "done", "summary": "Export as CSV", "request": REQUEST,
              "plan": {**PLAN, "recommendation": "ready", "repository": "P", "acceptance": "A CSV downloads",
                       "product_question": "Should the export include archived items?"}}
    host.reports[plan] = {**report, "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("send", plan, SEND_BACK)  # the agent first checks that the question is the owner's
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working" and open_agent_actions(ledger) == []

    host.now += 1
    host.reports[plan] = {**report, "at": host.now}  # the agent asks again
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "needs_triage"
    assert open_agent_actions(ledger) == [(item["id"], "riley", request_text(REQUEST))]
    assert pending_pings(ledger) == 1
    assert "Product question: Should the export include archived items?" in autopilot.sessions("P", item["id"])[0]["report"]


def test_a_plan_that_sets_an_item_aside_without_a_product_question_is_applied_without_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    note = ledger.capture("P", "riley", "c1", "Mid-November: monthly review")
    shipped = ledger.capture("P", "riley", "c2", "Fix the login page")
    repeat = ledger.capture("P", "riley", "c3", "Fix the login page again")
    unnamed = ledger.capture("P", "riley", "c4", "Fix login")
    undated = ledger.capture("P", "riley", "c5", "Clean up the logs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 5)
    autopilot.tick()

    def report(item, recommendation, **extra):
        host.reports[f"gf-{item['id']}-plan"] = {"status": "done", "summary": f"Summary for GF-{item['id']}", "at": host.now,
                                                 "plan": {**PLAN, "recommendation": recommendation, "repository": "P",
                                                          "product_question": "", "acceptance": "", **extra}}
    report(note, "deferred", until=(datetime.now(timezone.utc).date() + timedelta(days=14)).isoformat())
    report(shipped, "already_done")
    report(repeat, "duplicate", duplicate_of=shipped["id"])
    report(unnamed, "duplicate")
    report(undated, "deferred")
    autopilot.tick()

    assert [ledger.get_work("P", i["id"])["state"] for i in (note, shipped, repeat, unnamed, undated)] == [
        "deferred", "declined", "duplicate", "needs_triage", "needs_triage"]
    # A deferral with no date would set the item aside with no next step, so it goes back to the agent.
    assert ("resume", f"gf-{undated['id']}-plan", "Gemba board: the board cannot use your plan. The autopilot could "
            "not apply the plan (Later needs the date it comes back, and only Later has one). Correct the plan and "
            "report done again.") in host.calls
    # The agent corrects a plan that the board cannot use. The owner gets no request.
    assert ("resume", f"gf-{unnamed['id']}-plan", "Gemba board: the board cannot use your plan. The plan recommends "
            "duplicate, but it gives no item number. Correct the plan and report done again.") in host.calls
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0 and open_alerts(autopilot) == []
    reason = ledger.events("P", shipped["id"])[-1]["payload"]["reason"]
    assert reason.endswith(f"The plan recommends already done: Summary for GF-{shipped['id']}")


def test_the_agents_build_only_in_the_repository_of_the_project_and_on_its_work_branch(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    Workflow(ledger).register_project("P", "riley", "p1", revision=1, steward="riley", repos=["acme/shop"], hosts=["agents"])
    Workflow(ledger).register_project("W", "riley", "w1", revision=1, steward="riley", repos=["acme/website"], hosts=["agents"])
    shop = ledger.capture("P", "riley", "c1", "Split the cart package")
    website = ledger.capture("P", "riley", "c2", "Fix the website footer", detail="The footer overlaps the menu.")
    docs = ledger.capture("P", "riley", "c3", "Fix the docs index")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3, branch="main")
    autopilot.save_settings("P", "riley", "s2", True, 3)  # a save with no branch keeps the branch
    autopilot.tick()

    plan = f"gf-{shop['id']}-plan"
    assert host.targets[plan] == ("acme/shop", "main")
    assert host.pull_requests_read_from == "acme/shop"
    assert "worktree is acme/shop" in host.prompts[plan]

    # Agents write the repository freely.
    for item, repository in ((shop, "Shop (acme/shop)"), (website, "acme/website"), (docs, "acme/docs")):
        host.reports[f"gf-{item['id']}-plan"] = {"status": "done", "summary": "Plan", "at": host.now,
                                                 "plan": {**PLAN, "recommendation": "ready", "repository": repository,
                                                          "product_question": "", "acceptance": "It works"}}
    autopilot.tick()

    assert ledger.get_work("P", shop["id"])["state"] == "active"  # approved, and its build session started
    assert "opens a pull request against\nmain on acme/shop" in host.prompts[f"gf-{shop['id']}"]
    # Work for a repository with a board project moves there: a new item in that project, and this one declined.
    [moved] = ledger.list_work("W")
    assert (moved["title"], moved["state"]) == ("Fix the website footer", "needs_triage")
    assert moved["detail"] == f"The footer overlaps the menu.\n\nMoved from P GF-{website['id']}."
    assert ledger.get_work("P", website["id"])["state"] == "declined"
    assert ledger.events("P", website["id"])[-1]["payload"]["reason"] == (
        f"Moved to W as GF-{moved['id']}: the work is in acme/website")
    # Work for a repository with no board project stays in New requests, and the owner gets the step to add one.
    assert ledger.get_work("P", docs["id"])["state"] == "needs_triage"
    assert open_agent_actions(ledger) == [(docs["id"], "riley", (
        f"Add a board project for acme/docs? GF-{docs['id']} belongs there, and the agents build only in acme/shop.\n"
        "The agent planned this item and found that its work is in another repository. This request does not judge "
        "the item. Do not decline the item for this reason.\n"
        "Recommended: add the project in Settings with Add a project, so that the work for acme/docs is planned and "
        "built there.\n"
        "If you press Mark done: the agent plans the item again, and the board moves the item to the new project.\n"
        "If you send a reply: the agent follows it, for example to decline the item."))]


def test_the_owner_gets_one_request_for_a_board_project_of_a_repository_and_not_one_for_each_item(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    Workflow(ledger).register_project("P", "riley", "p1", revision=1, steward="riley", repos=["acme/shop"], hosts=["agents"])
    first = ledger.capture("P", "riley", "c1", "Fix the docs index")
    second = ledger.capture("P", "riley", "c2", "Fix the docs footer")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    docs_plan = {**PLAN, "recommendation": "ready", "repository": "acme/docs", "product_question": "", "acceptance": "It works"}
    host.reports[f"gf-{first['id']}-plan"] = {"status": "done", "summary": "Plan", "at": host.now, "plan": docs_plan}
    autopilot.tick()
    host.reports[f"gf-{second['id']}-plan"] = {"status": "done", "summary": "Plan", "at": host.now,
                                               "plan": {**docs_plan, "repository": "Docs (acme/docs)"}}
    autopilot.tick()

    [action] = [a for a in ledger.list_actions("P") if a["state"] == "open"]
    assert action["work_id"] == first["id"]
    assert action["body"].startswith(f"Add a board project for acme/docs? GF-{first['id']} belongs there")
    assert [s["reason"] for s in autopilot.sessions("P", second["id"])] == [f"Waits for GF-{first['id']}"]

    # The owner adds the project and marks the request done: the first item moves, and the second plans again.
    Workflow(ledger).register_project("D", "riley", "d1", revision=1, steward="riley", repos=["acme/docs"], hosts=["agents"])
    autopilot.close("P", first["id"], action["id"], "riley", "m1", action["version"])
    autopilot.tick()
    host.now += 1
    host.reports[f"gf-{first['id']}-plan"] = {"status": "done", "summary": "Plan", "at": host.now, "plan": docs_plan}
    autopilot.tick()
    autopilot.tick()
    assert ledger.get_work("P", first["id"])["state"] == "declined"
    assert [w["title"] for w in ledger.list_work("D")] == ["Fix the docs index"]
    assert autopilot.sessions("P", second["id"])[0]["state"] == "working"  # woken, to report its plan again


def test_a_work_branch_that_is_not_a_usual_branch_name_is_refused(tmp_path):
    autopilot = Autopilot(Ledger(tmp_path / "work.sqlite"), FakeHost())

    with pytest.raises(ValueError, match="Give the work branch a name"):
        autopilot.save_settings("P", "riley", "s1", True, 2, branch="-f; reboot")

    assert autopilot.settings("P")["branch"] == "dev"


def test_settings_from_before_the_work_branch_keep_dev(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    with closing(ledger._connect()) as db, db:
        db.execute("CREATE TABLE autopilot_settings(project TEXT PRIMARY KEY, enabled INTEGER NOT NULL, "
                   "max_sessions INTEGER NOT NULL, owner TEXT NOT NULL, updated_at TEXT NOT NULL)")
        db.execute("INSERT INTO autopilot_settings VALUES ('P', 1, 4, 'riley', 't')")

    settings = Autopilot(ledger, FakeHost()).settings("P")

    assert (settings["enabled"], settings["max_sessions"], settings["branch"]) == (1, 4, "dev")


def test_a_plan_with_an_empty_field_is_approved_without_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Speed up the build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()

    host.reports[f"gf-{item['id']}-plan"] = {"status": "done", "summary": "Cache the wheels", "at": host.now,
                                             "plan": {**PLAN, "recommendation": "ready", "repository": "P",
                                                      "product_question": "", "acceptance": "Under a minute",
                                                      "dependencies": ""}}
    autopilot.tick()

    assert open_agent_actions(ledger) == []
    assert ledger.get_work("P", item["id"])["state"] == "active"
    assert ledger.plan("P", item["id"]) == {**PLAN, "dependencies": "None"}


def test_a_plan_reported_without_its_fields_goes_back_to_its_agent_and_the_second_time_gives_an_alert(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Speed up the build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"

    host.reports[plan] = {"status": "done", "summary": "Cache the wheels", "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("resume", plan, ASK_FOR_PLAN)
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0

    host.now += 1
    host.reports[plan] = {"status": "done", "summary": "Cache the wheels", "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("resume", plan, "Gemba board: the board cannot use your plan. The plan session reported twice "
                              "without the plan fields. Correct the plan and report done again.")
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"
    assert open_agent_actions(ledger) == []
    assert open_alerts(autopilot) == [f"P: GF-{item['id']}: the board sent the plan back to its agent more than one time. "
                                      "The plan session reported twice without the plan fields. No step from you is necessary."]

    # A good plan ends it: the board approves the plan and closes the alert.
    host.now += 1
    host.reports[plan] = {"status": "done", "summary": "Cache the wheels", "at": host.now,
                          "plan": {**PLAN, "recommendation": "ready", "repository": "P", "product_question": "",
                                   "acceptance": "The build takes under a minute"}}
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "active" and open_alerts(autopilot) == []


def test_a_plan_that_its_agent_does_not_correct_in_two_tries_stops_and_waits_for_a_reply(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Speed up the build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"

    for report in (1, 2, 3):
        host.now += 1
        host.reports[plan] = {"status": "done", "summary": "Cache the wheels", "at": host.now}
        autopilot.tick()
        if report < 3:
            assert host.calls[-1][:2] == ("resume", plan)

    resumes = [call for call in host.calls if call[:2] == ("resume", plan)]
    assert len(resumes) == 2  # the third report is not sent back
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["state"], session["reason"]) == ("finished", PLAN_NEEDS_OWNER)
    assert open_agent_actions(ledger) == []
    assert open_alerts(autopilot) == [
        f"P: GF-{item['id']}: the agent did not correct its plan in two tries. The plan session reported twice without "
        "the plan fields. The board stopped the work on this item, so that the agent does not use up the plan of its "
        "tool. Other work goes on. To start it again, reply to the session on the item page."]

    # The owner's reply starts the plan session again.
    autopilot.ask("P", item["id"], "riley", "a1", "reply", "Use the report tool of the plugin and fill in each plan field.")
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"


def test_the_autopilot_takes_work_in_the_roadmaps_order(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    undated = ledger.capture("P", "riley", "c1", "No dates")
    ledger.schedule("P", "riley", "d0", undated["id"], 0, None, None)  # a person cleared its days
    later = ledger.capture("P", "riley", "c2", "Starts in December")
    sooner = ledger.capture("P", "riley", "c3", "Starts on Monday")
    ledger.schedule("P", "riley", "d1", later["id"], 0, "2026-12-01", "2026-12-05")
    ledger.schedule("P", "riley", "d2", sooner["id"], 0, "2026-11-09", "2026-11-13")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)

    assert [(purpose, w["id"]) for purpose, w in autopilot.queue("P")] == [
        ("plan", sooner["id"]), ("plan", later["id"]), ("plan", undated["id"])]
    autopilot.tick()
    assert [c[1] for c in host.calls] == [f"gf-{sooner['id']}-plan", f"gf-{later['id']}-plan", f"gf-{undated['id']}-plan"]
    assert autopilot.queue("P") == []


def test_a_reply_that_restarts_a_finished_session_waits_for_a_free_slot(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    second = ledger.capture("P", "riley", "c2", "Second")
    third = ledger.capture("P", "riley", "c3", "Third")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    question = {"status": "done", "summary": "Plan", "request": REQUEST,
                "plan": {**PLAN, "recommendation": "ready", "repository": "P", "acceptance": "It works",
                         "product_question": "Which one?"}}
    autopilot.tick()
    report_two_times(autopilot, host, f"gf-{first['id']}-plan", question)
    assert host.calls[-1][:2] == ("start", f"gf-{second['id']}-plan")

    autopilot.ask("P", first["id"], "riley", "q1", "reply", "The first one")
    assert open_agent_actions(ledger) == []  # answering is the owner's whole part, even while the reply waits
    autopilot.tick()
    assert not any(c[0] == "resume" for c in host.calls)  # the only slot is taken

    report_two_times(autopilot, host, f"gf-{second['id']}-plan", question)
    assert host.calls[-1] == ("resume", f"gf-{first['id']}-plan", "The first one")  # before the third item's plan
    assert not any(c[:2] == ("start", f"gf-{third['id']}-plan") for c in host.calls)


def test_a_question_goes_back_to_the_agent_once_then_reaches_the_owner_and_the_reply_reaches_the_session(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    assert host.calls == [("start", name, "claude")]
    assert ledger.get_work("P", item["id"])["state"] == "needs_triage"  # a plan session changes nothing on the board

    question = {"status": "question", "summary": "Which runner is slow? runner-1 and runner-2 both run the suite. I measured both.",
                "request": REQUEST}
    host.reports[name] = {**question, "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("send", name, SEND_BACK)  # the agent first checks that the question is the owner's
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working" and open_agent_actions(ledger) == []

    host.now += 1
    host.reports[name] = {**question, "at": host.now}  # the agent asks again
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "needs_you"
    # The board writes the action from the request, one part on each line; the item page shows the whole report.
    assert open_agent_actions(ledger) == [(item["id"], "riley", (
        "Which of the two test machines must run the slow tests?\n"
        "The slow tests take two hours, and each machine can run them.\n"
        "Recommended: The second machine, because it is free at night.\n"
        "If you press Mark done: I use the second machine.\n"
        "If you send a reply: Name the machine, and I use it."))]
    assert autopilot.sessions("P", item["id"])[0]["report"].endswith("I measured both.")

    autopilot.ask("P", item["id"], "riley", "q1", "reply", "runner-2")
    autopilot.tick()
    assert host.calls[-1] == ("send", name, "runner-2")
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"
    assert open_agent_actions(ledger) == []

    # Deciding the item in triage ends its plan session and removes its worktree.
    ledger.transition("P", "riley", "t1", item["id"], 1, "declined", reason="Not needed")
    autopilot.tick()
    assert ("close", name) in host.calls
    assert autopilot.sessions("P", item["id"])[0]["state"] == "closed"


def test_a_session_that_names_a_finished_item_again_and_again_waits_and_the_owner_gets_an_alert(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Update the exception list")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    blocked = {"status": "blocked", "summary": "Waits for GF-999 to merge.", "blocked_by": [999]}

    # The board tells the agent that it cannot wait for the item that it named.
    report_two_times(autopilot, host, name, blocked)
    assert "The board cannot make you wait for GF-999" in host.calls[-1][2]
    assert open_alerts(autopilot) == []

    # The same report again: the session waits, and the owner gets one alert.
    host.now += 1
    host.reports[name] = {**blocked, "at": host.now}
    calls = len(host.calls)
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["reason"] == NOT_CLEAR_AGAIN
    assert not any(call[0] in ("resume", "send") for call in host.calls[calls:])
    assert len(open_alerts(autopilot)) == 1 and f"GF-{item['id']}: {name} asked for you again and again" in open_alerts(autopilot)[0]

    # After 30 minutes the board wakes the session. The alert stays open until a report that the board can use.
    host.now += RETRY_SECONDS
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working" and len(open_alerts(autopilot)) == 1
    assert "The board cannot make you wait for GF-999" in host.calls[-1][2]
    host.now += 1
    host.reports[name] = {"status": "blocked", "summary": "The slow tests need a machine.", "request": REQUEST, "at": host.now}
    autopilot.tick()
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "needs_you" and open_alerts(autopilot) == []


def test_a_request_without_the_boards_form_goes_back_to_the_agent_and_the_owner_does_not_see_it(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    technical = {**REQUEST, "decision": "Should run_all in tools/ci.sh use runner-2?"}
    report_two_times(autopilot, host, name, {"status": "blocked", "summary": "The slow tests need a machine.", "request": technical})
    assert host.calls[-1] == ("resume", name, SEND_BACK_NOT_CLEAR.format(
        fault="these parts of the request have technical language: decision"))
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working" and open_agent_actions(ledger) == []

    host.now += 1
    host.reports[name] = {"status": "blocked", "summary": "The slow tests need a machine.", "request": REQUEST, "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "needs_you"
    assert [body.split("?")[0] for _, _, body in open_agent_actions(ledger)] == ["Which of the two test machines must run the slow tests"]


def test_a_reply_to_a_session_whose_tool_is_at_the_ceiling_goes_to_another_tool_with_the_report_and_the_answer(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    report_two_times(autopilot, host, name, {"status": "question", "summary": "Which runner is slow?", "request": REQUEST})
    assert autopilot.sessions("P", item["id"])[0]["state"] == "needs_you"

    # While it waits for the answer, Claude reaches the ceiling.
    host.usage_report = {"claude": {"at": time.time(), "seven_day": {"used_percentage": 93, "resets_at": time.time() + 86400}},
                         "codex": None, "agy": None}
    autopilot.ask("P", item["id"], "riley", "q1", "reply", "runner-2")
    autopilot.tick()
    assert host.calls[-2:] == [("stop", name), ("start", name, "codex")]  # nothing is sent to the Claude session
    assert "you take over this task from a claude session" in host.prompts[name]
    assert host.prompts[name].endswith("Which runner is slow?\n\nThe owner's answer, which you now act on:\n\nrunner-2")
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"]) == ("codex", "working")
    assert open_agent_actions(ledger) == []


def test_a_reply_that_cannot_be_delivered_gives_the_owner_a_new_action(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    report_two_times(autopilot, host, name, {"status": "question", "summary": "Which runner is slow?", "request": REQUEST})

    def send_fails(name, text):
        raise HostError("the agent container did not answer")

    host.send = send_fails
    autopilot.ask("P", item["id"], "riley", "q1", "reply", "runner-2")
    autopilot.tick()

    assert open_agent_actions(ledger) == [(item["id"], "riley", f"GF-{item['id']}: Your reply was not delivered "
                                           "(the agent container did not answer). Send it again.")]
    session = autopilot.sessions("P", item["id"])[0]
    assert session["state"] == "needs_you"  # so the reply form stays on the item page
    assert autopilot.requests(session["id"])[0]["result"] == "Not delivered: the agent container did not answer"


def test_a_quiet_session_is_nudged_once_then_another_tool_takes_it_and_the_owner_is_not_asked(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.now += QUIET_SECONDS
    autopilot.tick()
    assert host.calls[-1] == ("send", name, NUDGE)

    host.now += 60  # the next minute: the nudge has five minutes to help
    autopilot.tick()
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["state"], session["reason"]) == ("working", autopilot_module.NUDGED)
    assert open_alerts(autopilot) == []

    host.now += QUIET_SECONDS - 60  # still nothing five minutes after the nudge, and no report
    autopilot.tick()
    assert host.calls[-2:] == [("stop", name), ("start", name, "codex")]  # at once: the work does not wait
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"]) == ("codex", "working")
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0
    assert open_alerts(autopilot) == [
        f"Claude did not work: {name} was silent for ten minutes and did not answer the reminder of the board. {TOOL_HELD}"]


def test_a_claude_session_at_the_limit_of_its_model_goes_on_with_the_next_model_of_claude_at_once(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    host.now = time.time()  # the board keeps the model out until the real time of the reset
    host.tools_report = {
        "claude": dict(installed=True, version="2.1", signed_in=True, models=[["fable", "high"], ["opus", "high"]]),
        "codex": dict(installed=True, version="0.172", signed_in=True, models=[["sun-9.1", "max"]]),
        "agy": dict(installed=False, version="", signed_in=None),
        "opencode": dict(installed=False, version="", signed_in=None)}
    autopilot = Autopilot(ledger, host)
    # The made-up data of Artificial Analysis: (model, effort, name, released, score, cost).
    autopilot.read_models = lambda key: [("claude-fable-9", "high", "Claude Fable 9 (High)", "2026-03-01", 60, 900),
                                         ("claude-opus-9", "high", "Claude Opus 9 (High)", "2026-03-01", 58, 700),
                                         ("sun-9-1", "max", "Sun 9.1 (Max)", "2026-02-01", 55, 700)]
    autopilot.save_model_key("P", "riley", "k1", "the-key")
    autopilot.tick()  # with the autopilot off, the board reads the tools and the data
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    assert host.calls[-1] == ("start", name, "claude") and host.models[name] == ("fable", "high")

    # Claude Code stops at the limit of Fable and waits for a choice. The session is quiet.
    host.screens[name] = ("❯ Plan the item\n  ⎿  You've hit your Fable limit · resets 9am (UTC)\n\n"
                          "  What do you want to do?\n  ❯ 1. Stop and wait for limit to reset")
    host.now += QUIET_SECONDS
    autopilot.tick()

    # No nudge, no alert, and Claude Code is not held: the session goes on with Opus, the next model of Claude.
    assert host.calls[-2:] == [("stop", name), ("start", name, "claude")]
    assert host.models[name] == ("opus", "high")
    assert open_alerts(autopilot) == []
    assert autopilot.models()["chosen"]["claude"]["plan"]["model"] == "opus"  # for each new session until the reset


def test_a_nudged_agent_that_reports_that_it_waits_for_its_own_command_keeps_its_task(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.now += QUIET_SECONDS  # the agent started a long test run: its screen does not change
    autopilot.tick()
    assert host.calls[-1] == ("send", name, NUDGE)

    host.now += 20
    host.activity[name] = host.now
    host.reports[name] = {"status": "progress", "summary": "I wait for the race tests.", "at": host.now}
    autopilot.tick()
    host.now += QUIET_SECONDS - 20  # five minutes after the nudge, and the test run still runs
    autopilot.tick()
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"], session["reason"]) == ("claude", "working", "")
    assert not any(c[0] in ("stop", "start") for c in host.calls[1:])
    assert open_alerts(autopilot) == []


def test_a_stalled_session_that_works_again_by_itself_is_working_again(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    not_there = dict(installed=False, version="", signed_in=None)
    host.tools_report = {"codex": not_there, "agy": not_there}  # no other tool can take the task of a silent session
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    host.now += QUIET_SECONDS
    autopilot.tick()
    host.now += QUIET_SECONDS  # still nothing after the nudge
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["reason"] == STALLED

    host.now += 30
    host.activity[name] = host.now  # a long command of the agent came to its end, say
    autopilot.tick()
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"], session["reason"]) == ("claude", "working", "")


def test_a_session_that_ends_again_after_its_restart_goes_to_another_tool_at_once_and_its_tool_is_held(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.activity.pop(name)  # its tmux session is gone
    autopilot.tick()
    assert host.calls[-1] == ("resume", name, RESTART)

    host.activity.pop(name)  # gone again soon after the restart: the tool is denied access, say
    autopilot.tick()
    assert host.calls[-2:] == [("stop", name), ("start", name, "codex")]
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"]) == ("codex", "working")
    assert open_agent_actions(ledger) == []
    assert open_alerts(autopilot) == [f"Claude did not work: {name} ended two times before it reported done. {TOOL_HELD}"]


def test_an_item_that_ends_its_session_in_each_tool_stalls_and_is_not_passed_on_without_end(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    for _ in range(3):  # Claude, then Codex, then Antigravity
        host.activity.pop(name)
        autopilot.tick()  # the restart
        host.activity.pop(name)
        autopilot.tick()  # ended again

    # Each tool that plans is held now. No tool that works is free, so the session waits for the next try.
    assert [c[2] for c in host.calls if c[0] == "start"] == ["claude", "codex", "agy"]
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"], session["reason"]) == ("agy", "finished", STALLED)
    assert len(open_alerts(autopilot)) == 3


def test_a_session_that_ends_is_restarted_once_then_each_30_minutes_while_no_other_tool_is_free(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.activity.pop(name)  # its tmux session is gone
    autopilot.tick()
    assert host.calls[-1] == ("resume", name, RESTART)

    # The other tools are at their usage ceiling, so no tool can take the session.
    resets = time.time() + 86400
    host.usage_report = {
        "claude": None,
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 93, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}
    host.activity.pop(name)  # gone again soon after the restart
    autopilot.tick()
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["state"], session["reason"]) == ("finished", STALLED)
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0

    host.now += RETRY_SECONDS  # its own tool starts it again
    autopilot.tick()
    assert host.calls[-2:] == [("stop", name), ("resume", name, RESTART)]
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"]) == ("claude", "working")
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0


def test_the_cap_and_protected_todos_limit_what_starts(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    protected = ledger.capture("P", "riley", "c0", "Refactor packet", origin="0" * 64 + "/todo/474")
    first = ledger.capture("P", "riley", "c1", "First")
    ledger.capture("P", "riley", "c2", "Second")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)

    autopilot.tick()
    assert host.calls == []  # autopilot is off until the owner turns it on

    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    autopilot.tick()
    assert host.calls == [("start", f"gf-{first['id']}-plan", "claude")]
    assert all(s["work_id"] != protected["id"] for s in autopilot.sessions("P"))


def test_a_tool_that_cannot_start_does_not_stop_the_factory(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    second = ledger.capture("P", "riley", "c2", "Second")
    host = FakeHost()
    working_start = host.start

    def start_without_claude(name, tool, prompt, repository, branch, model=None, effort=None):
        if tool == "claude":
            host.calls.append(("start", name, tool))
            raise HostError("claude exited at start")
        working_start(name, tool, prompt, repository, branch)

    host.start = start_without_claude
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    one, two = f"gf-{first['id']}-plan", f"gf-{second['id']}-plan"
    # The first item goes to the next tool, and the second item does not try the tool that failed.
    assert host.calls == [("start", one, "claude"), ("stop", one), ("start", one, "codex"), ("start", two, "agy")]
    assert autopilot.settings("P")["enabled"] == 1
    assert open_agent_actions(ledger) == []
    # Another tool started the item, so the fault is in Claude. The owner gets one alert.
    assert open_alerts(autopilot) == [f"Claude did not work: {one} did not start (claude exited at start). {TOOL_HELD}"]


def test_a_tool_that_did_not_work_is_the_last_choice_until_one_of_its_sessions_reports(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    host = FakeHost()
    working_start = host.start

    def start_without_claude(name, tool, prompt, repository, branch, model=None, effort=None):
        if tool == "claude":
            raise HostError("claude exited at start")
        working_start(name, tool, prompt, repository, branch)

    host.start = start_without_claude
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    assert len(open_alerts(autopilot)) == 1  # Claude is held

    host.start = working_start  # Claude works again, but the board does not know that
    ledger.capture("P", "riley", "c2", "Second")
    ledger.capture("P", "riley", "c3", "Third")
    autopilot.tick()
    # Claude has no session and the other tools have one each, but Claude is held: the other tools go first.
    assert [c[2] for c in host.calls if c[0] == "start"] == ["codex", "agy", "codex"]

    # With the other tools at their usage ceiling, Claude takes their sessions. Its first report ends the hold.
    resets = time.time() + 86400
    host.usage_report = {
        "claude": None,
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 93, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}
    autopilot.tick()
    assert {s["tool"] for s in autopilot.sessions("P")} == {"claude"}
    host.reports[f"gf-{first['id']}-plan"] = {"status": "question", "summary": "Which one?", "at": host.now}
    autopilot.tick()
    assert open_alerts(autopilot) == [] and len(autopilot.alerts()) == 1  # the closed alert stays as a record


def test_a_tool_is_held_for_one_day_then_it_gets_work_again_and_a_new_fault_is_a_new_alert(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "work.sqlite")
    ledger.capture("P", "riley", "c1", "First")
    host = FakeHost()
    working_start = host.start

    def start_without_claude(name, tool, prompt, repository, branch, model=None, effort=None):
        host.calls.append(("start", name, tool))
        if tool == "claude":
            raise HostError("claude exited at start")
        working_start(name, tool, prompt, repository, branch)

    host.start = start_without_claude
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    assert len(autopilot.alerts()) == 1

    monkeypatch.setattr(autopilot_module, "HOLD_SECONDS", 0)  # the day of the hold is over
    second = ledger.capture("P", "riley", "c2", "Second")
    autopilot.tick()
    assert ("start", f"gf-{second['id']}-plan", "claude") in host.calls  # Claude is the first choice again
    assert len(open_alerts(autopilot)) == 1 and len(autopilot.alerts()) == 2


def test_when_no_tool_can_start_the_autopilot_stays_on_and_tells_the_owner_once(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    ledger.transition("P", "riley", "r1", first["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    second = ledger.capture("P", "riley", "c2", "Second")
    host = FakeHost()
    working_start = host.start

    def full_disk(name, tool, prompt, repository, branch, model=None, effort=None):
        host.calls.append(("start", name, tool))
        raise HostError("the agent container has only 5 GB of free disk")

    host.start = full_disk
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    autopilot.tick()
    build = f"gf-{first['id']}"
    plan = f"gf-{second['id']}-plan"
    # Each tick tries each tool one time for the first item. The cause can be that item alone, so the tick tries one
    # more item, then stops. OpenCode is not tried: its usual model does a small build only.
    tries = [(build, "claude"), (build, "codex"), (build, "agy"), (plan, "claude"), (plan, "codex"), (plan, "agy")]
    one_tick = [call for name, tool in tries for call in (("start", name, tool), ("stop", name))]
    assert host.calls == one_tick * 2
    assert autopilot.settings("P")["enabled"] == 1
    assert autopilot.sessions("P") == []
    assert ledger.get_work("P", first["id"])["state"] == "ready"
    # The fault is in the factory, so it is an alert and not a request on the item. Two runs make one alert.
    assert open_agent_actions(ledger) == []
    # No tool started the item, so the cause is not one tool: no tool is held.
    assert open_alerts(autopilot) == [f"P: New agents cannot start. GF-{first['id']} did not start (the agent container "
                                      "has only 5 GB of free disk). The autopilot stays on and tries again each minute. "
                                      "This alert closes by itself."]

    host.start = working_start  # the disk has space again
    autopilot.tick()
    assert {s["name"] for s in autopilot.sessions("P")} == {build, f"gf-{second['id']}-plan"}
    assert open_alerts(autopilot) == [] and len(autopilot.alerts()) == 1  # the closed alert stays as a record


def test_turning_the_autopilot_off_closes_the_alert_that_agents_cannot_start(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    ledger.capture("P", "riley", "c1", "First")
    host = FakeHost()

    def start_fails(name, tool, prompt, repository, branch, model=None, effort=None):
        raise HostError("the agent container has only 5 GB of free disk")

    host.start = start_fails
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    assert len(open_alerts(autopilot)) == 1

    autopilot.save_settings("P", "riley", "s2", False, 2)
    assert open_alerts(autopilot) == []


def test_a_build_session_is_stopped_again_when_its_item_left_ready(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "First")
    ready = ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    host = FakeHost()
    working_start = host.start

    def start_while_the_owner_moves_the_item(name, tool, prompt, repository, branch, model=None, effort=None):
        working_start(name, tool, prompt, repository, branch)
        ledger.transition("P", "riley", "r2", item["id"], ready["version"], "needs_triage")

    host.start = start_while_the_owner_moves_the_item
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)

    autopilot.tick()
    build = f"gf-{item['id']}"
    assert host.calls[:2] == [("start", build, "claude"), ("stop", build)]
    assert all(s["name"] != build for s in autopilot.sessions("P"))
    assert ledger.get_work("P", item["id"])["state"] == "needs_triage"
    assert open_agent_actions(ledger) == []


def test_a_session_that_waits_for_the_owner_or_is_stalled_holds_no_slot(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    second = ledger.capture("P", "riley", "c2", "Second")
    third = ledger.capture("P", "riley", "c3", "Third")
    host = FakeHost()
    not_there = dict(installed=False, version="", signed_in=None)
    host.tools_report = {"codex": not_there, "agy": not_there}  # no other tool can take the task of a silent session
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()

    report_two_times(autopilot, host, f"gf-{first['id']}-plan", {"status": "question", "summary": "Which one?", "request": REQUEST})
    assert host.calls[-1][:2] == ("start", f"gf-{second['id']}-plan")  # other work goes on while the owner answers

    autopilot.ask("P", first["id"], "riley", "q1", "reply", "The first one")
    autopilot.tick()
    assert host.calls[-1][:2] == ("start", f"gf-{second['id']}-plan")  # the reply waits for the only slot

    host.now += QUIET_SECONDS
    autopilot.tick()
    host.now += QUIET_SECONDS  # still quiet after the nudge
    autopilot.tick()
    assert autopilot.sessions("P", second["id"])[0]["reason"] == STALLED
    assert host.calls[-1] == ("send", f"gf-{first['id']}-plan", "The first one")  # the stalled session gave up the slot
    assert not any(c[:2] == ("start", f"gf-{third['id']}-plan") for c in host.calls)  # the answered session holds it now

    host.now += RETRY_SECONDS
    host.activity[f"gf-{first['id']}-plan"] = host.now  # the answered session still works
    autopilot.tick()
    assert host.calls[-1] == ("send", f"gf-{first['id']}-plan", "The first one")  # the stalled session waits for a free slot


def test_a_tool_that_did_not_work_still_gets_work_but_as_the_last_choice(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    silent = ledger.capture("P", "riley", "c1", "First")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 6)
    autopilot.tick()
    host.now += QUIET_SECONDS
    autopilot.tick()
    host.now += QUIET_SECONDS  # still quiet after the nudge: Codex takes the task
    autopilot.tick()
    assert autopilot.sessions("P", silent["id"])[0]["tool"] == "codex"

    for n in range(4):
        ledger.capture("P", "riley", f"more{n}", f"More work {n}")
    autopilot.tick()
    # Whatever stopped the Claude session, a lost sign-in say, can stop the next one too: the other tools go first.
    assert [c[2] for c in host.calls if c[0] == "start"] == ["claude", "codex", "agy", "codex", "agy", "codex"]

    # With the other tools at their usage ceiling, Claude takes the new work, and the owner is not asked.
    resets = time.time() + 86400
    host.usage_report = {
        "claude": None,
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 93, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}
    last = ledger.capture("P", "riley", "last", "One more")
    autopilot.tick()
    assert host.calls[-1] == ("start", f"gf-{last['id']}-plan", "claude")
    assert open_agent_actions(ledger) == []


def test_the_tools_of_the_board_are_the_harness_files_and_a_new_one_gets_work(tmp_path, monkeypatch):
    # The board has no list of tool names: its tools are the files agent_host/harnesses/<tool>.sh, in the tie order.
    assert autopilot_module.TOOLS == ("claude", "codex", "agy", "opencode")
    # One more harness file, for the tool "fifth". The agent host reports that only this tool is installed.
    monkeypatch.setattr(autopilot_module, "TOOLS", (*autopilot_module.TOOLS, "fifth"))
    monkeypatch.setattr(autopilot_module, "UPDATE_SECONDS", float("inf"))  # no update: it reads the report again
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    host.tools_report = {"claude": dict(installed=False, version="", signed_in=None),
                         "codex": dict(installed=False, version="", signed_in=None),
                         "agy": dict(installed=False, version="", signed_in=None),
                         "opencode": dict(installed=False, version="", signed_in=None),
                         "fifth": dict(installed=True, version="1.0", signed_in=True, title="Fifth Tool")}
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    assert host.calls == [("start", f"gf-{item['id']}-plan", "fifth")]
    assert autopilot.sessions("P", item["id"])[0]["tool"] == "fifth"
    # The pages show the name that the harness gives. A tool with no reported name shows its own name.
    assert autopilot.tool_titles() == {"claude": "Claude", "codex": "Codex", "agy": "Agy", "opencode": "Opencode",
                                       "fifth": "Fifth Tool"}


def test_an_agent_fills_in_the_boards_forms_with_its_report_and_a_proposal_waits_for_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.reports[name] = {
        "status": "progress", "at": host.now, "summary": "No step for you: I split the refactor.",
        "new_items": [{"title": "Remove the dead proxy flag", "detail": "Nothing reads it."}],
        "split": ["Move the router", "Move the handlers"],
        "schedule": {"start": "2026-11-10", "target": "2026-11-20"},
        "signal": {"title": "The lint check fails at random", "detail": "3 of the last 10 runs."},
        "proposal": {"question": "Run the lint check once per pull request", "hypothesis": "Fewer reruns",
                     "intervention": "Drop the push trigger", "measure": "rework",
                     "case": "Each rerun costs 6 minutes of runner time."},
    }
    autopilot.tick()
    autopilot.tick()  # the report is read once: a second tick adds nothing
    work = {w["title"]: w for w in ledger.list_work("P")}

    # new_items: a new item in New requests, made by the session.
    assert work["Remove the dead proxy flag"]["state"] == "needs_triage"
    assert work["Remove the dead proxy flag"]["creator"] == name
    # split: each part is a child item of this item.
    with closing(ledger._connect()) as db:
        children = [r[0] for r in db.execute("SELECT child FROM wf_children WHERE project='P' AND parent=?", (item["id"],))]
    assert children == [work["Move the router"]["id"], work["Move the handlers"]["id"]]
    # The item's own build does the first part, and each part waits for the part before it.
    router, handlers = work["Move the router"]["id"], work["Move the handlers"]["id"]
    assert work["Move the handlers"]["detail"].endswith(f"It starts after GF-{router} is finished.")
    assert autopilot._waiting_items("P") == {router, handlers}
    # schedule: the item's roadmap days.
    assert ledger.work_dates("P")[item["id"]]["start"] == "2026-11-10"
    assert ledger.work_dates("P")[item["id"]]["target"] == "2026-11-20"
    # signal: an item for the factory to investigate.
    assert work["Signal: The lint check fails at random"]["state"] == "needs_triage"
    # proposal: in Needs a look first, so nothing plans it, and the owner gets the decision with the agent's case.
    proposal = work["Improvement: Run the lint check once per pull request"]
    assert proposal["state"] == "discovery"
    # The measure that the change must make lower is the last line of the detail. The Improvements page reads it.
    assert proposal["detail"].endswith("\n\nMeasure: rework")
    assert (proposal["id"], "riley",
            "Decide whether the factory changes how it works: Run the lint check once per pull request. "
            "When you press Approve: the agents plan this change and build it. "
            "When you press Decline: the proposal is closed and nothing changes. "
            "The agent recommends Approve, and gives this case: Each rerun costs 6 minutes of runner time."
            ) in open_agent_actions(ledger)
    assert len(ledger.list_work("P")) == 6  # the item, one new item, two parts, the signal and the proposal
    # The item page lists what the forms recorded.
    assert "Board forms:\n- new item: GF-" in autopilot.sessions("P", item["id"])[0]["report"]


def test_only_the_owner_closes_answers_approves_or_declines_an_agent_action(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    host.reports[name] = {
        "status": "question", "at": host.now, "summary": "Which proxy do you mean?",
        "proposal": {"question": "Run the lint check once per pull request", "hypothesis": "Fewer reruns",
                     "intervention": "Drop the push trigger", "measure": "rework", "case": "Reruns cost time."},
    }
    autopilot.tick()
    host.now += 1
    # The board sent the first question back to the agent; the agent asks again, so the item has an action for the owner too.
    host.reports[name] = {"status": "question", "at": host.now, "summary": "Which proxy do you mean?", "request": REQUEST}
    autopilot.tick()
    proposal = next(w for w in ledger.list_work("P") if w["title"].startswith("Improvement: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == proposal["id"])

    for agent in ("autopilot", "factory-lead", name, f"gf-{item['id']}"):
        with pytest.raises(LedgerConflict, match="is an agent"):
            autopilot.decide("P", proposal["id"], action["id"], agent, f"{agent}/d", proposal["version"], action["version"], True)
        with pytest.raises(LedgerConflict, match="is an agent"):
            autopilot.close("P", proposal["id"], action["id"], agent, f"{agent}/c", action["version"])
        with pytest.raises(LedgerConflict, match="is an agent"):
            autopilot.ask("P", item["id"], agent, f"{agent}/a", "reply", "The main proxy")
    # The report forms only propose: another tick does not approve it.
    autopilot.tick()
    assert ledger.get_work("P", proposal["id"])["state"] == "discovery"
    assert sorted(w for w, _, _ in open_agent_actions(ledger)) == [item["id"], proposal["id"]]

    autopilot.decide("P", proposal["id"], action["id"], "riley", "d1", proposal["version"], action["version"], True)

    assert ledger.get_work("P", proposal["id"])["state"] == "needs_triage"
    assert [w for w, _, _ in open_agent_actions(ledger)] == [item["id"]]


def test_a_change_that_the_owner_wants_with_an_approval_reaches_the_agent_that_plans_the_proposal(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    proposal = ledger.capture("P", "gf-1", "c1", "Improvement: Fewer review rounds")
    proposal = ledger.transition("P", "gf-1", "t1", proposal["id"], proposal["version"], "discovery")
    autopilot._open_action("P", proposal["id"], "Decide whether the factory changes how it works: fewer review rounds.")
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == proposal["id"])

    autopilot.decide("P", proposal["id"], action["id"], "riley", "d1", proposal["version"], action["version"], True,
                     note="Yes, but only for small builds.")
    autopilot.tick()

    assert [(m["speaker"], m["body"]) for m in ledger.messages("P", proposal["id"])] == [("riley", "Yes, but only for small builds.")]
    assert "riley wrote on this item: Yes, but only for small builds." in host.prompts[f"gf-{proposal['id']}-plan"]


def test_a_split_of_an_item_that_cannot_take_parts_is_refused_and_captures_no_part(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    ledger.transition("P", "riley", "t1", item["id"], item["version"], "deferred",
                      until=(datetime.now(timezone.utc).date() + timedelta(days=30)).isoformat())
    autopilot = Autopilot(ledger, FakeHost())

    lines = autopilot._fill_forms("P", {"name": "gf-1-plan", "work_id": item["id"]}, {"at": 1, "split": ["Move the router"]})

    assert lines == [f"- split: not recorded (GF-{item['id']} is deferred, and only an item in New requests or Ready "
                     "takes parts; report the parts as new_items)"]
    assert [w["title"] for w in ledger.list_work("P")] == ["Refactor the proxy"]
    with closing(ledger._connect()) as db:
        assert db.execute("SELECT count(*) FROM wf_children").fetchone()[0] == 0


def test_a_proposal_without_a_known_measure_is_not_recorded(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    autopilot = Autopilot(ledger, FakeHost())
    session = {"name": f"gf-{item['id']}-plan", "work_id": item["id"]}
    proposal = {"question": "Run the lint check once per pull request", "hypothesis": "Fewer reruns",
                "intervention": "Drop the push trigger", "measure": "Reruns per week", "case": "Reruns cost time."}

    lines = autopilot._fill_forms("P", session, {"at": 1, "proposal": proposal})

    assert lines == ["- proposal: not recorded (the proposal needs a measure: lead_time, rework, tokens, requests)"]
    assert [w["title"] for w in ledger.list_work("P")] == ["Refactor the proxy"]


def test_the_plugin_checks_the_forms_and_writes_them_into_the_report(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6").mkdir()

    refused = plugin.report({"session": "gf-6", "status": "progress", "summary": "Split", "schedule": {"start": "2026-11-10"}})
    assert refused == "schedule needs text for: start, target"
    assert not (tmp_path / "gf-6" / "report.json").exists()

    assert plugin.report({"session": "gf-6", "status": "progress", "summary": "Split",
                          "split": ["Move the router"]}) == "Reported to the Gemba board."
    assert '"split": ["Move the router"]' in (tmp_path / "gf-6" / "report.json").read_text()

    proposal = {"question": "Run the lint check once per pull request", "hypothesis": "Fewer reruns",
                "intervention": "Drop the push trigger", "measure": "Reruns per week", "case": "Reruns cost time."}
    refused = plugin.report({"session": "gf-6", "status": "progress", "summary": "A proposal.", "proposal": proposal})
    assert refused == "proposal measure must be one of: lead_time, rework, tokens, requests"

    (tmp_path / "factory-qa").mkdir()
    refused = plugin.report({"session": "factory-qa", "status": "progress", "summary": "Disk",
                             "alert_work": [{"alert": "1", "doing": "I free the disk."}]})
    assert refused.startswith("alert_work is a list of at most 20 entries.")
    assert plugin.report({"session": "factory-qa", "status": "progress", "summary": "Disk",
                          "alert_work": [{"alert": 1, "doing": "I free the disk."}]}) == "Reported to the Gemba board."
    assert '"alert_work": [{"alert": 1, "doing": "I free the disk."}]' in (tmp_path / "factory-qa" / "report.json").read_text()

    refused = plugin.report({"session": "factory-qa", "status": "progress", "summary": "Waits",
                             "waits": [{"item": 7, "wait": "GF-6"}]})
    assert refused.startswith("waits is a list of at most 20 entries.")
    assert plugin.report({"session": "factory-qa", "status": "progress", "summary": "Waits",
                          "waits": [{"item": 7, "wait": "GF-6", "action": "Ended", "end": True}]}) == "Reported to the Gemba board."
    assert '"waits": [{"item": 7, "wait": "GF-6", "action": "Ended", "end": true}]' in (tmp_path / "factory-qa" / "report.json").read_text()


def test_the_plugin_refuses_a_report_that_asks_for_the_owner_without_the_parts_of_a_request(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6").mkdir()
    assert plugin.REQUEST_FIELDS == autopilot_module.REQUEST_FIELDS

    refused = plugin.report({"session": "gf-6", "status": "blocked", "summary": "The sign-in ended.",
                             "request": {"decision": "Sign in to the coding tool again."}})
    assert refused == "A report that asks for the owner needs request with text for: decision, background, recommendation, mark_done, reply"
    assert not (tmp_path / "gf-6" / "report.json").exists()

    assert plugin.report({"session": "gf-6", "status": "blocked", "summary": "The sign-in ended.",
                          "request": REQUEST}) == "Reported to the Gemba board."
    assert json.loads((tmp_path / "gf-6" / "report.json").read_text())["request"] == REQUEST

    # A plan with a product question asks for the owner also.
    (tmp_path / "gf-6-plan").mkdir()
    plan = {**{f: "Fixture" for f in plugin.PLAN["required"]}, "recommendation": "ready", "size": "small"}
    assert plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan}) == refused


def test_the_plugin_refuses_a_done_report_of_a_build_that_does_not_say_if_the_goal_is_reached(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6").mkdir()

    refused = plugin.report({"session": "gf-6", "status": "done", "summary": "The gate failed."})
    assert refused.startswith("A build session's done report needs goal: reached or not reached.")
    assert not (tmp_path / "gf-6" / "report.json").exists()

    assert plugin.report({"session": "gf-6", "status": "done", "summary": "The gate failed.",
                          "goal": "not reached"}) == "Reported to the Gemba board."
    assert json.loads((tmp_path / "gf-6" / "report.json").read_text())["goal"] == "not reached"

    # The build session of a "Review PR" item sends its verdict, and the board reads it there.
    assert plugin.report({"session": "gf-6", "status": "done", "summary": "Approved the pull request.",
                          "goal": "reached", "verdict": "approve"}) == "Reported to the Gemba board."
    assert json.loads((tmp_path / "gf-6" / "report.json").read_text())["verdict"] == "approve"


def test_a_progress_report_does_not_replace_a_done_report_that_the_board_did_not_answer(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    folder = tmp_path / "gf-6"
    folder.mkdir()
    assert plugin.report({"session": "gf-6", "status": "done", "summary": "Built.",
                          "goal": "reached"}) == "Reported to the Gemba board."

    kept = plugin.report({"session": "gf-6", "status": "progress", "summary": "A correction of the report."})

    assert kept == "Recorded. Your last report stands, because the board did not answer it yet."
    assert json.loads((folder / "report.json").read_text())["status"] == "done"
    assert len((folder / "reports.jsonl").read_text().splitlines()) == 2  # the log keeps each report

    # The board sent the session a message, so the session works again and its progress shows.
    (folder / "reply.md").write_text("The review asks for a change.")
    os.utime(folder / "reply.md", (time.time() + 5, time.time() + 5))
    assert plugin.report({"session": "gf-6", "status": "progress", "summary": "I make the change."}) == "Reported to the Gemba board."
    assert json.loads((folder / "report.json").read_text())["status"] == "progress"


def test_the_plugin_asks_agents_for_the_ledgers_plan_fields():
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    assert tuple(plugin.PLAN_FIELDS) == tuple(PLAN_FIELDS)


def test_the_plugin_refuses_a_recommendation_the_board_cannot_apply(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6-plan").mkdir()
    plan = {**{f: "Fixture" for f in plugin.PLAN["required"]}, "size": "small", "product_question": ""}
    assert set(plugin.PLAN["properties"]["recommendation"]["enum"]) == set(autopilot_module.TRIAGE_STATE)
    assert set(plugin.PLAN["properties"]["size"]["enum"]) == set(model_choice.SIZES)

    plan["recommendation"] = "ready, cut from XL to S"  # as a real plan session wrote it
    refused = plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan})
    plan["recommendation"] = "duplicate"
    duplicate_without_item = plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan})
    plan["recommendation"] = "deferred"
    deferred_without_date = plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan})
    assert refused.startswith("plan.recommendation must be exactly one of: ready, deferred")
    assert duplicate_without_item.startswith("With recommendation duplicate, give duplicate_of")
    assert deferred_without_date.startswith("With recommendation deferred, give until: the day the item comes back")
    plan["recommendation"], plan["size"] = "ready", "a small one"
    unknown_size = plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan})
    assert unknown_size == "plan.size must be exactly one of: small, normal, large."
    assert not (tmp_path / "gf-6-plan" / "report.json").exists()

    plan["size"] = "small"
    plan["acceptance"] = "x" * 16385  # the board keeps at most 16384 characters: a cut would lose the end
    too_long = plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan})
    assert too_long.startswith("These plan fields are too long: acceptance.")
    plan["acceptance"] = "x" * 16384
    assert plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan}) == "Reported to the Gemba board."
    assert len(json.loads((tmp_path / "gf-6-plan" / "report.json").read_text())["plan"]["acceptance"]) == 16384
    assert '"recommendation": "ready"' in (tmp_path / "gf-6-plan" / "report.json").read_text()

    # GF-582, 2026-12-06: the plugin checked the date of a deferred plan but did not pass it on, so the board sent
    # the plan back twice for a date that the agent gave.
    plan["recommendation"], plan["until"] = "deferred", "2027-01-04"
    assert plugin.report({"session": "gf-6-plan", "status": "done", "summary": "Plan", "plan": plan}) == "Reported to the Gemba board."
    assert json.loads((tmp_path / "gf-6-plan" / "report.json").read_text())["plan"]["until"] == "2027-01-04"


def test_usage_is_read_from_claudes_status_line_codexs_log_and_agys_quota_and_unreadable_windows_are_left_out():
    usage = {  # what gemba-session usage prints
        "claude": {"at": 1000.5, "session": "s1", "five_hour": {"used_percentage": 42, "resets_at": 5000},
                   "seven_day": {"used_percentage": "a lot", "resets_at": 9000}},
        "codex": {"at": "2026-11-08T10:21:34.336Z", "limit_id": "codex", "secondary": None,
                  "primary": {"used_percent": 86.0, "window_minutes": 10080, "resets_at": 1794590354}},
        "agy": {"at": 1001.0, "seven_day": {"used_percentage": 1.0, "resets_at": 8000}},
        "opencode": {"at": 1002.0, "month": {"used_percentage": 64, "resets_at": 9500}},  # only OpenCode has a month
    }
    codex_read = datetime(2026, 11, 8, 10, 21, 34, 336000, tzinfo=timezone.utc).timestamp()
    assert readings(usage) == [("claude", 300, 42, 5000, 1000.5), ("agy", 10080, 1.0, 8000, 1001.0),
                              ("opencode", 43200, 64, 9500, 1002.0), ("codex", 10080, 86.0, 1794590354, codex_read)]
    assert readings({"claude": None, "codex": None}) == []
    assert readings(["not", "an", "object"]) == []


def test_a_session_whose_tool_reaches_the_usage_ceiling_is_handed_to_another_tool_and_a_third_tool_reviews_it(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="The test passes 20 times", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item['id']}", f"gf-{item['id']}-review"
    assert host.calls == [("start", build, "claude")]

    host.usage_report = {"claude": {"at": time.time(), "five_hour": {"used_percentage": 91, "resets_at": time.time() + 3600}},
                         "codex": None}
    autopilot.tick()
    assert host.calls[1:] == [("stop", build), ("start", build, "codex")]
    assert "The test passes 20 times" in host.prompts[build]  # the build's own task
    assert "you take over this task from a claude session" in host.prompts[build] and f"screen of {build}" in host.prompts[build]
    session = autopilot.sessions("P", item["id"])[0]
    assert (session["tool"], session["state"], session["reason"]) == ("codex", "working", "Handed over from claude")
    assert open_agent_actions(ledger) == []

    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    # Claude is at the ceiling, so agy, the only other tool, reviews the Codex build.
    assert host.calls[-2:] == [("stop", build), ("start", review, "agy")]


def test_a_tool_that_is_not_signed_in_or_not_installed_gets_no_session(tmp_path, monkeypatch):
    monkeypatch.setattr(autopilot_module, "UPDATE_SECONDS", float("inf"))  # no update: it reads the report again
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    host.tools_report = {"claude": dict(installed=True, version="2.1.332", signed_in=False),
                         "codex": dict(installed=False, version="", signed_in=None),
                         "agy": dict(installed=True, version="1.5.20", signed_in=None),  # Antigravity cannot tell
                         # Without the report plugin, a session of the tool cannot report to the board.
                         "opencode": dict(installed=True, version="2.4", signed_in=True, plugin=False)}
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    assert host.calls == [("start", f"gf-{item['id']}-plan", "agy")]
    assert [(t["tool"], t["usable"]) for t in autopilot.tools()] == [("agy", True), ("claude", False), ("codex", False),
                                                                     ("opencode", False)]

    host.tools_report = {}  # the board asks again only after TOOLS_SECONDS, so the first report still counts
    autopilot.tick()
    assert len(autopilot.tools()) == 4


def test_a_session_starts_with_the_model_that_the_board_chose_for_its_tool_and_kind_of_work(tmp_path, monkeypatch):
    monkeypatch.setattr(autopilot_module, "UPDATE_SECONDS", float("inf"))  # no update: it reads the report again
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    second = ledger.capture("P", "riley", "c2", "Fix the slow test")
    host = FakeHost()
    host.tools_report = {
        "claude": dict(installed=True, version="2.1", signed_in=True, models=[["opus", "high"]]),
        "codex": dict(installed=True, version="0.172", signed_in=True, models=[["sun-9.1", "max"], ["sun-9.1", "xhigh"]]),
        "agy": dict(installed=True, version="1.5", signed_in=None, models=[])}  # this tool reports no models
    autopilot = Autopilot(ledger, host)
    keys = []

    def read_models(key):  # the made-up data of Artificial Analysis: (model, effort, name, released, score, cost)
        keys.append(key)
        return [("claude-opus-9", "high", "Claude Opus 9 (High)", "2026-03-01", 40, 10),
                ("sun-9-1", "max", "Sun 9.1 (Max)", "2026-02-01", 60, 900),
                ("sun-9-1", "xhigh", "Sun 9.1 (Xhigh)", "2026-02-01", 55, 300)]

    autopilot.read_models = read_models
    autopilot.save_model_key("P", "riley", "k1", "the-key")
    autopilot.tick()  # with the autopilot off, the board reads the tools and the data too
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    autopilot.tick()  # the data is read one time each day, not in each run

    # The best score is 60, and a plan needs 85 percent of it (51). Claude Code has no such model, so it gets no plan.
    # Codex runs the better of its two good ones: the two cost less than the highest cost of a plan. Antigravity runs
    # its usual model. The two tools share the work.
    assert keys == ["the-key"]
    assert host.calls == [("start", f"gf-{first['id']}-plan", "codex"), ("start", f"gf-{second['id']}-plan", "agy")]
    assert host.models == {f"gf-{first['id']}-plan": ("sun-9.1", "max"), f"gf-{second['id']}-plan": (None, None)}
    # The board keeps the model of each session, and the Agents page shows it.
    assert [(row["model"], row["effort"]) for row in reversed(autopilot.sessions("P"))] == [("sun-9.1", "max"), ("", "")]

    def read_fails(key):
        raise model_choice.ReadError("Artificial Analysis refused the key")

    autopilot.read_models = read_fails
    monkeypatch.setattr(model_choice, "READ_SECONDS", 0)  # the next day
    autopilot.tick()

    assert open_alerts(autopilot) == ["The board could not read the model scores of Artificial Analysis (Artificial "
                                      "Analysis refused the key). The scores of the last good read stay in use and get "
                                      "older. The board tries again each day. When the key is refused, enter a new key "
                                      "in Settings, under Models. This alert closes by itself after a good read."]
    assert autopilot.models()["chosen"]["codex"]["plan"]["effort"] == "max"

    autopilot.save_model_key("P", "riley", "k2", "")  # the owner removes the key
    assert open_alerts(autopilot) == [] and autopilot.models()["chosen"] == {}
    with closing(sqlite3.connect(tmp_path / "work.sqlite")) as db:  # the records of the two commands do not hold the key
        assert "the-key" not in str(db.execute("SELECT * FROM events").fetchall() + db.execute("SELECT * FROM commands").fetchall())


def test_the_plan_tells_the_size_of_a_build_and_the_tool_that_used_the_least_of_its_plan_gets_the_work(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    small = ledger.capture("P", "riley", "c1", "Find why the test fails")
    normal = ledger.capture("P", "riley", "c2", "Add the export")
    host = FakeHost()
    host.tools_report = {
        "claude": dict(installed=True, version="2.1", signed_in=True, models=[["opus", "high"]]),
        "codex": dict(installed=True, version="0.172", signed_in=True, models=[["sun-9.1", "max"], ["sun-9.1", "low"]]),
        "agy": dict(installed=False, version="", signed_in=None),
        "opencode": dict(installed=False, version="", signed_in=None)}
    resets = time.time() + 3600
    host.usage_report = {  # Claude Code used 20 percent of its plan and Codex 60 percent
        "claude": {"at": time.time(), "five_hour": {"used_percentage": 20, "resets_at": resets}},
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 60, "window_minutes": 10080, "resets_at": resets}},
        "agy": None}
    autopilot = Autopilot(ledger, host)
    # The made-up data of Artificial Analysis: (model, effort, name, released, score, cost).
    autopilot.read_models = lambda key: [("claude-opus-9", "high", "Claude Opus 9 (High)", "2026-03-01", 60, 900),
                                         ("sun-9-1", "max", "Sun 9.1 (Max)", "2026-02-01", 58, 700),
                                         ("sun-9-1", "low", "Sun 9.1 (Low)", "2026-02-01", 30, 40)]
    autopilot.save_model_key("P", "riley", "k1", "the-key")
    autopilot.tick()  # with the autopilot off, the board reads the tools and the data
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()  # the two plan sessions start
    plan = {**PLAN, "recommendation": "ready", "repository": "P", "product_question": "", "acceptance": "It works"}
    host.reports[f"gf-{small['id']}-plan"] = {"status": "done", "summary": "Run the test alone and read its output",
                                              "at": host.now, "plan": {**plan, "size": "small"}}
    host.reports[f"gf-{normal['id']}-plan"] = {"status": "done", "summary": "Add the route", "at": host.now,
                                               "plan": plan}  # a plan with no size gives a build of normal size

    autopilot.tick()

    # The best score is 60. A plan needs 51, and the two tools have such a model below the highest cost of a plan
    # (4000). Claude Code used less of its plan, so it gets the two plans, and the build of normal size too.
    # The highest cost of a small build is 600. The model of Claude Code costs 900, so Claude Code comes last for
    # the small build. Codex gets it, and runs its small model: its max effort costs 700.
    assert [call[2] for call in host.calls if call[0] == "start"] == ["claude", "claude", "codex", "claude"]
    assert host.models == {f"gf-{small['id']}-plan": ("opus", "high"), f"gf-{normal['id']}-plan": ("opus", "high"),
                           f"gf-{small['id']}": ("sun-9.1", "low"), f"gf-{normal['id']}": ("opus", "high")}
    plan_session = autopilot.sessions("P", small["id"])[-1]  # the open build session is first
    assert "Size: small" in plan_session["report"]  # the item page shows the size


def test_the_host_starts_a_session_with_the_chosen_model_and_reports_the_models_of_each_tool(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    folder = tmp_path / "gemba-sessions" / "gf-7"
    folder.mkdir(parents=True)
    # gemba-session puts ~/.local/bin first on its PATH, so a tool that the host has installed cannot replace a stand-in.
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    stand_ins = {
        # The /usage screen of Claude Code: the account is at 60 percent, and Fable at its own limit.
        "tmux": f"""echo "$@" >> {tmp_path}/tmux.log
if [ "$1" = capture-pane ]; then
  printf '❯\\nCurrent week (all models)\\n██ 60%% used\\nCurrent week (Fable)\\n████ 100%% used\\n'
fi""",
        "sleep": "true",  # the script waits 5 seconds to see that the tool did not exit at start
        "claude": "echo 2.1.332",
        "codex": """[ "$1" = debug ] || { echo codex-cli 0.172.0; exit; }
echo '{"models": [{"slug": "sun-9.1", "visibility": "list", "supported_reasoning_levels": [{"effort": "high"}, {"effort": "max"}]},
                  {"slug": "sun-8", "visibility": "hide", "supported_reasoning_levels": [{"effort": "high"}]}]}'""",
        "agy": """[ "$1" = models ] || { echo 1.5.20; exit; }
echo "Fetching available models..."
printf 'star-2-high\tStar 2 (High)\nstar-router\tStar Router\n'""",
        "opencode": """case "$1" in
  api) echo '{"data": [{"providerID": "opencode", "modelID": "beam-free", "variants": []},
                       {"providerID": "opencode-go", "modelID": "deepseek-v4.1-flash", "variants": [{"id": "high"}, {"id": "max"}]},
                       {"providerID": "opencode-go", "modelID": "hy4-flash-free", "variants": [{"id": "high"}]},
                       {"providerID": "opencode-go", "modelID": "kimi-k3.1-pro", "variants": []}]}' ;;
  auth) echo "1 credentials stored" ;;
  session) printf 'ses_6\tgf-6\nses_7\tgf-7\n' ;;
  *) echo 2.4.3 ;;
esac""",
        # The public model list of the OpenCode Go plan, with the dollars that the plan gives each model for a month.
        "curl": """echo '{"data": [{"id": "deepseek-v4.1-flash", "go": {"monthly_usage": {"go": 100, "go-plus": 200}}},
                       {"id": "kimi-k3.1-pro", "go": {"monthly_usage": {"go": 60, "go-plus": 120}}},
                       {"id": "beam-free", "go": {"monthly_usage": null}}]}'""",
    }
    for name, body in stand_ins.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)

    def run(command):
        env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command}
        return subprocess.run(["bash", str(script)], env=env, input="Go on", capture_output=True, text=True)

    tools = json.loads(run("tools").stdout)
    assert tools["codex"]["models"] == [["sun-9.1", "high"], ["sun-9.1", "max"]]
    assert tools["agy"]["models"] == [["star-2", "high"], ["star-router", ""]]
    assert tools["codex"]["version"] == "codex-cli 0.172.0"
    # A Claude model at its own limit is not reported, so the board chooses the next model of Claude at once.
    assert ["fable", "medium"] not in tools["claude"]["models"] and ["opus", "medium"] in tools["claude"]["models"]
    # Of OpenCode, only the models of the paid plan: the free models are for small tasks. OpenCode names the efforts
    # of a model its variants, and each model also runs with none.
    assert tools["opencode"]["models"] == [["deepseek-v4.1-flash", ""], ["deepseek-v4.1-flash", "high"],
                                           ["deepseek-v4.1-flash", "max"], ["kimi-k3.1-pro", ""]]
    assert tools["opencode"]["allowances"] == {"deepseek-v4.1-flash": 100, "kimi-k3.1-pro": 60}
    assert tools["opencode"]["signed_in"] is True
    # With no model list, the board cannot know how fast a model uses up the plan. So OpenCode then reports no model.
    (bin_dir / "curl").write_text("#!/bin/sh\nexit 22\n")
    assert json.loads(run("tools").stdout)["opencode"]["models"] == []

    # start saves the model and the effort in the folder of the session, and each restart of the session uses them.
    (folder / "model").write_text("star-2\n")
    (folder / "effort").write_text("high\n")
    assert run("resume gf-7 agy").returncode == 0
    (folder / "model").write_text("\n")  # the board chose none
    (folder / "effort").write_text("\n")
    assert run("resume gf-7 agy").returncode == 0
    (tmp_path / "gemba-worktrees" / "gf-7").mkdir(parents=True)  # opencode lists the conversations from the worktree
    assert run("resume gf-7 opencode").returncode == 0
    (folder / "model").write_text("deepseek-v4.1-flash\n")
    (folder / "effort").write_text("max\n")
    assert run("resume gf-7 opencode").returncode == 0
    starts = [line for line in (tmp_path / "tmux.log").read_text().splitlines()
              if line.startswith("new-session") and "gemba-usage" not in line]
    assert ["--model star-2-high" in starts[0], "--model gemini-4-argon-high" in starts[1]] == [True, True]
    # OpenCode has one list of conversations for all sessions, so a restart names the conversation of this session.
    assert "--auto --model opencode-go/deepseek-v4.1-flash --title gf-7 --session ses_7 " in starts[2]
    assert "--auto --model opencode-go/deepseek-v4.1-flash#max --title gf-7 " in starts[3]

    refused = run("start gf-7 claude owner/repository dev opus[1m] high")
    assert (refused.returncode, refused.stderr.strip()) == (2, "bad model")


def test_a_harness_file_that_is_added_to_the_folder_is_a_tool_that_the_host_reports_and_starts(tmp_path):
    # A copy of the host files with one more harness, for the program "fifth". Nothing else names the new tool.
    host = tmp_path / "agent_host"
    shutil.copytree(Path(__file__).resolve().parents[3] / "gemba/agents/agent_host", host)
    (host / "harnesses" / "fifth.sh").write_text("""
harness_title() { echo "Fifth Tool"; }
harness_default() { echo "five-1 high"; }
harness_needs_effort() { true; }
harness_takes_text() { true; }
harness_start() { tmux new-session -d -s "$name" -c "$wt" fifth --model "$1" --effort "$2" "$3"; }
harness_activity() { echo "$2"; }
harness_signed_in() { echo true; }
harness_models() { echo '{"models": [["five-1", "high"]]}'; }
harness_usage() { echo null; }
harness_tokens() { echo null; }
harness_update() { fifth update; }
harness_plugin_installed() { echo null; }
harness_install_plugin() { echo "not supported" >&2; return 6; }
""")
    # gemba-session puts ~/.local/bin first on its PATH, so a tool that the host has installed cannot replace a stand-in.
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    stand_ins = {
        "fifth": "echo fifth 1.0",
        # The session is there after the tool started in it.
        "tmux": f"""echo "$@" >> {tmp_path}/tmux.log
[ "$1" = new-session ] && touch {tmp_path}/session-runs
[ "$1" != has-session ] || [ -f {tmp_path}/session-runs ]""",
        "sleep": "true",  # the script waits 5 seconds to see that the tool did not exit at start
        "df": "echo 'Filesystem 1024-blocks Used Available Capacity Mounted on'; echo '/dev/disk 100000000 1 99999999 1% /'",
    }
    for name, body in stand_ins.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    worktree = tmp_path / "gemba-worktrees" / "gf-7"
    worktree.mkdir(parents=True)  # the worktree is there, so the start asks nothing of GitHub

    def run(command):
        env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command}
        return subprocess.run(["bash", str(host / "gemba-session")], env=env, input="Do the task", capture_output=True, text=True)

    tools = json.loads(run("tools").stdout)
    assert sorted(tools) == ["agy", "claude", "codex", "fifth", "opencode"]
    assert tools["fifth"] == {"title": "Fifth Tool", "installed": True, "version": "fifth 1.0", "signed_in": True,
                              "plugin": None, "models": [["five-1", "high"]]}

    started = run("start gf-7 fifth owner/repository dev")
    assert started.returncode == 0, started.stderr
    folder = tmp_path / "gemba-sessions" / "gf-7"
    message = f"Read {folder}/prompt.md and do what it says. Your session name is gf-7."
    assert f"new-session -d -s gf-7 -c {worktree.resolve()} fifth --model five-1 --effort high {message}\n" in (tmp_path / "tmux.log").read_text()
    # The prompt has the house rules from the folder of the script, then the task of the board.
    prompt = (folder / "prompt.md").read_text()
    assert (host / "common.md").read_text() in prompt and prompt.endswith("Do the task")

    refused = run("start gf-8 sixth owner/repository dev")
    assert (refused.returncode, refused.stderr.strip()) == (2, "bad tool")


def test_the_host_registers_the_report_plugin_in_each_tool_and_a_second_call_changes_nothing(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    plugin = script.parent / "gemba_plugin.py"
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    log = tmp_path / "calls.log"
    # Each stand-in records its arguments, and it knows the plugin after its "mcp add", as the real tool does:
    # claude and codex answer "mcp get", and opencode and agy each write their file of MCP servers.
    stand_ins = {
        "claude": f"""echo "claude $*" >> {log}
[ "$2" = add ] && touch {tmp_path}/claude-knows
[ "$2" != get ] || [ -f {tmp_path}/claude-knows ]""",
        "codex": f"""echo "codex $*" >> {log}
[ "$2" = add ] && touch {tmp_path}/codex-knows
[ "$2" != get ] || [ -f {tmp_path}/codex-knows ]""",
        "opencode": f"""echo "opencode $*" >> {log}
[ "$2" = add ] && mkdir -p {tmp_path}/.config/opencode && echo '{{"mcp": {{"servers": {{"gemba": {{"type": "local"}}}}}}}}' > {tmp_path}/.config/opencode/opencode.json
true""",
        "agy": f"""echo "agy $*" >> {log}
[ "$2" = add ] && mkdir -p {tmp_path}/.gemini/config && echo '{{"mcpServers": {{"gemba": {{"command": "python3"}}}}}}' > {tmp_path}/.gemini/config/mcp_config.json
true""",
        "tmux": "exit 1",  # no screen: the tools report then has each model of Claude
        "curl": "exit 22",  # no network: the tools report then has no model of OpenCode
    }
    for name, body in stand_ins.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)

    def run(command):
        env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command}
        return subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)

    registered = lambda: {tool: report["plugin"] for tool, report in json.loads(run("tools").stdout).items()}
    assert registered() == {"agy": False, "claude": False, "codex": False, "opencode": False}

    for tool in ("claude", "codex", "agy", "opencode"):
        first, second = run(f"install-plugin {tool}"), run(f"install-plugin {tool}")
        assert (first.returncode, second.returncode) == (0, 0), first.stderr + second.stderr

    # Each tool got its own command one time: the second call saw the plugin and added nothing.
    assert [line for line in log.read_text().splitlines() if " mcp add " in line] == [
        f"claude mcp add --scope user gemba -- python3 {plugin}",
        f"codex mcp add gemba -- python3 {plugin}",
        f"agy mcp add gemba python3 {plugin}",
        f"opencode mcp add --global gemba -- python3 {plugin}"]
    assert registered() == {"agy": True, "claude": True, "codex": True, "opencode": True}

    refused = run("install-plugin sixth")
    assert (refused.returncode, refused.stderr.strip()) == (2, "bad tool")


def test_the_host_script_finds_its_files_when_it_is_called_through_a_link(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    link = tmp_path / "sbin" / "gemba-session"
    link.parent.mkdir()
    link.symlink_to(script)
    # The home folder has no .profile and none of the tools.
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

    listed = subprocess.run(["bash", str(link), "tools"], env=env, capture_output=True, text=True)

    assert listed.returncode == 0, listed.stderr
    tools = json.loads(listed.stdout)
    assert sorted(tools) == ["agy", "claude", "codex", "opencode"]  # the files of the folder harnesses beside the script
    assert tools["agy"]["title"] == "Antigravity"


def test_the_host_counts_the_tokens_of_each_tool_and_day_without_the_reads_from_the_cache(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    midnight = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)
    today, yesterday = midnight.date().isoformat(), (midnight - timedelta(days=1)).date().isoformat()

    # Claude Code writes an answer again each time it grows: the second line replaces the first.
    usage = lambda **tokens: {"input_tokens": 0, "cache_read_input_tokens": 5000, **tokens}
    claude_log = tmp_path / ".claude" / "projects" / "a-project" / "a-session.jsonl"
    claude_log.parent.mkdir(parents=True)
    claude_log.write_text("\n".join(json.dumps(line) for line in [
        {"timestamp": f"{yesterday}T10:00:00Z", "requestId": "r1",
         "message": {"id": "m1", "usage": usage(input_tokens=10, cache_creation_input_tokens=100, output_tokens=1)}},
        {"timestamp": f"{yesterday}T10:00:05Z", "requestId": "r1",
         "message": {"id": "m1", "usage": usage(input_tokens=10, cache_creation_input_tokens=100, output_tokens=40)}},
        {"timestamp": f"{today}T10:00:00Z", "requestId": "r2", "message": {"id": "m2", "usage": usage(input_tokens=3, output_tokens=7)}},
    ]))

    # Codex writes the running total of the session. This log continues an earlier one, so its first total is not new.
    count = lambda moment, total, last: {"timestamp": moment, "payload": {"type": "token_count", "info": {
        "total_token_usage": dict(zip(("input_tokens", "cached_input_tokens", "output_tokens"), total)),
        "last_token_usage": dict(zip(("input_tokens", "cached_input_tokens", "output_tokens"), last))}}}
    codex_log = tmp_path / ".codex" / "sessions" / "2026" / "11" / "29" / "rollout-1.jsonl"
    codex_log.parent.mkdir(parents=True)
    codex_log.write_text("\n".join(json.dumps(line) for line in [
        count(f"{yesterday}T10:00:00Z", total=(9000, 8000, 500), last=(300, 200, 50)),  # 150 new
        count(f"{today}T10:00:00Z", total=(9600, 8400, 700), last=(600, 400, 200)),     # 400 more than before
        count(f"{today}T10:00:09Z", total=(9600, 8400, 700), last=(600, 400, 200)),     # written again: nothing new
    ]))

    # opencode stats gives one sum for the last n days.
    stats = lambda first_day, **tokens: json.dumps({"range": {"from": int(first_day.timestamp() * 1000)}, "tokens": tokens})
    (tmp_path / "one-day.json").write_text(stats(midnight, input=10, output=20, reasoning=5, cache={"read": 9000, "write": 25}))
    (tmp_path / "more-days.json").write_text(stats(midnight - timedelta(days=1), input=60, output=50, reasoning=5,
                                                   cache={"read": 9900, "write": 45}))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "opencode").write_text(f'#!/bin/sh\n[ "$4" = 1 ] && cat {tmp_path}/one-day.json || cat {tmp_path}/more-days.json\n')
    (bin_dir / "opencode").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "tokens"}

    counted = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)

    assert counted == {"claude": {yesterday: 150, today: 10}, "codex": {yesterday: 150, today: 400}, "agy": None,
                       "opencode": {today: 60, yesterday: 100}}


def test_each_day_the_board_updates_each_tool_that_has_no_session_on_the_screen(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    host.tools_report = {"claude": dict(installed=True, version="2.1", signed_in=True),
                         "codex": dict(installed=True, version="0.172", signed_in=True)}
    host.update_fails = {"codex"}
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()  # no session is on the screen yet: Claude Code is updated, and then it gets the plan
    autopilot.tick()
    autopilot.tick()

    # One tool in each run. Claude Code has a session after the first run, so only Codex is due in the second run.
    assert host.calls == [("update", "claude"), ("start", f"gf-{item['id']}-plan", "claude"), ("update", "codex")]
    assert [(t["tool"], t["version"], t["result"]) for t in autopilot.tools()] == [
        ("claude", "2.1 new", "2.1 → 2.1 new"), ("codex", "0.172", "Failed: npm error code EACCES")]
    # A failed update is an alert of the factory. It is no work item: no agent can repair the agent host.
    assert open_alerts(autopilot) == ["Codex needs an update by hand. The board could not update this tool (npm error "
                                      "code EACCES). Update it on the computer where the agents run. The board tries "
                                      "again each day."]
    assert [w["title"] for w in ledger.list_work("P")] == ["Fix the flaky test"]


def test_a_tool_with_no_update_command_gets_no_alert(tmp_path):
    # The harness guide tells a harness with no update command to answer "not supported".
    def no_update_command(tool):
        raise HostError("not supported")

    host = FakeHost()
    host.tools_report = {"claude": dict(installed=True, version="2.1", signed_in=True)}
    host.update = no_update_command
    autopilot = Autopilot(Ledger(tmp_path / "work.sqlite"), host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    assert autopilot.tools()[0]["result"] == "The tool has no update command"
    assert open_alerts(autopilot) == []


def test_with_the_autopilot_off_the_board_updates_no_tool(tmp_path):
    host = FakeHost()
    host.tools_report = {"claude": dict(installed=True, version="2.1", signed_in=True)}
    autopilot = Autopilot(Ledger(tmp_path / "work.sqlite"), host)

    autopilot.tick()

    assert host.calls == [] and autopilot.tools()[0]["result"] is None


def test_while_every_tool_is_at_the_ceiling_nothing_starts_and_a_stalled_session_waits_without_a_ping(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    plan = f"gf-{first['id']}-plan"
    second = ledger.capture("P", "riley", "c2", "Second")
    resets = time.time() + 3600
    host.usage_report = {
        "claude": {"at": time.time(), "five_hour": {"used_percentage": 95, "resets_at": resets}},
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 90, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}

    host.now += QUIET_SECONDS
    autopilot.tick()
    assert host.calls == [("start", plan, "claude")]  # no plan for the second item, no nudge, no handover
    assert autopilot.sessions("P", first["id"])[0]["reason"] == AT_LIMIT
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0

    host.usage_report["codex"]["primary"]["used_percent"] = 50  # say, Codex's window reset
    autopilot.tick()
    assert host.calls[1:] == [("stop", plan), ("start", plan, "codex"), ("start", f"gf-{second['id']}-plan", "codex")]


def test_opencode_has_no_usage_ceiling_and_its_usual_model_takes_small_builds_only(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    to_build = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()  # Claude Code plans the item
    host.reports[f"gf-{to_build['id']}-plan"] = {
        "status": "done", "summary": "Run the test alone and read its output", "at": host.now,
        "plan": {**PLAN, "recommendation": "ready", "repository": "P", "product_question": "", "acceptance": "It works",
                 "size": "small"}}
    normal = ledger.capture("P", "riley", "c2", "A build of normal size")
    ledger.transition("P", "riley", "r2", normal["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    ledger.capture("P", "riley", "c3", "An item with no plan")
    resets = time.time() + 3600  # then each other tool reaches its ceiling
    host.usage_report = {
        "claude": {"at": time.time(), "five_hour": {"used_percentage": 95, "resets_at": resets}},
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 90, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}

    autopilot.tick()

    assert [call for call in host.calls if call[0] == "start"] == [("start", f"gf-{to_build['id']}-plan", "claude"),
                                                                   ("start", f"gf-{to_build['id']}", "opencode")]
    # The plan and the build of normal size wait for a tool below its ceiling, and that is no fault.
    assert open_alerts(autopilot) == []

    host.reports[f"gf-{to_build['id']}"] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    assert not any(c[0] == "start" and c[1].endswith("-review") for c in host.calls)  # OpenCode does not review its own build


def test_an_item_waits_without_an_alert_while_each_installed_tool_is_at_the_ceiling(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    host = FakeHost()
    host.tools_report = {"opencode": dict(installed=False, version="", signed_in=None)}  # say, the owner removed it
    resets = time.time() + 3600
    host.usage_report = {
        "claude": {"at": time.time(), "five_hour": {"used_percentage": 95, "resets_at": resets}},
        "codex": {"at": "2026-11-08T10:21:34Z", "primary": {"used_percent": 90, "window_minutes": 10080, "resets_at": resets}},
        "agy": {"at": time.time(), "seven_day": {"used_percentage": 100, "resets_at": resets}}}
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    assert host.calls == [] and open_alerts(autopilot) == []


def test_the_board_keeps_the_highest_token_count_of_each_tool_and_day(tmp_path):
    host = FakeHost()
    autopilot = Autopilot(Ledger(tmp_path / "work.sqlite"), host)
    host.tokens_report = {"claude": {"2026-11-27": 500, "2026-11-28": 900}, "codex": {"2026-11-28": 300},
                          "agy": None, "opencode": None}  # Antigravity keeps no record; OpenCode gave no answer
    autopilot.tick()

    host.tokens_report = {"claude": {"2026-11-28": 1200}, "codex": {"2026-11-28": 100}}  # Codex removed an old log
    autopilot._record_tokens(host.tokens())

    assert [(r["tool"], r["day"], r["tokens"]) for r in autopilot.tokens("2026-11-28")] == [
        ("claude", "2026-11-28", 1200), ("codex", "2026-11-28", 300)]


def test_the_autopilots_sessions_take_their_departments_wip_slots_like_enrolled_agents(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    second = ledger.capture("P", "riley", "c2", "Second")
    for n, item in enumerate((first, second)):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    workflow.set_capacity("P", "admin", "capacity", "engineering", 1)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    assert host.calls == [("start", f"gf-{first['id']}", "claude")]  # the second build waits for engineering's one slot
    assert [(d["role"], d["holds"], d["slots"], d["waiting"]) for d in autopilot.departments("P")] == [
        ("planning", 0, None, 0), ("engineering", 1, 1, 1), ("qa", 0, None, 0)]


def test_a_department_that_stays_short_asks_the_owner_once_for_one_more_agent(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(3)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    workflow.set_capacity("P", "admin", "capacity", "engineering", 1)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()  # one build starts; two builds wait for the one agent of engineering
    working = f"gf-{builds[0]['id']}"

    host.now += SHORT_SECONDS - 1
    host.activity[working] = host.now
    autopilot.tick()
    assert open_agent_actions(ledger) == []  # not short for long enough

    host.now += 1
    host.activity[working] = host.now
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"] == "Department size: add one agent to Engineering")
    assert request["state"] == "discovery"
    assert open_agent_actions(ledger) == [(request["id"], "riley", (
        "Add one agent to Engineering? 2 items wait. Engineering then runs 2 agents at one time, not 1. "
        "This raises the cost of agent runs."))]
    assert autopilot.departments("P")[1]["request"] == request["id"]

    host.now += SHORT_SECONDS
    host.activity[working] = host.now
    autopilot.tick()
    assert len(open_agent_actions(ledger)) == 1  # no second request while one is open
    assert autopilot.departments("P")[1]["slots"] == 1  # the size waits for the owner


def test_approve_adds_one_agent_to_the_department_and_the_waiting_work_starts(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    workflow.set_capacity("P", "admin", "capacity", "engineering", 1)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    host.now += SHORT_SECONDS
    host.activity[f"gf-{builds[0]['id']}"] = host.now
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"].startswith("Department size: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])

    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], True)
    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], True)  # sent twice

    engineering = autopilot.departments("P")[1]
    assert (engineering["slots"], engineering["approved"], engineering["request"]) == (2, 2, None)
    assert autopilot.settings("P")["max_sessions"] == 3  # the total had room, so it stays
    assert ledger.get_work("P", request["id"])["state"] == "done"
    assert open_agent_actions(ledger) == []
    autopilot.tick()
    assert ("start", f"gf-{builds[1]['id']}", "codex") in host.calls


def test_after_decline_the_autopilot_does_not_ask_again_for_seven_days(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    workflow.set_capacity("P", "admin", "capacity", "engineering", 1)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    working = f"gf-{builds[0]['id']}"
    host.now += SHORT_SECONDS
    host.activity[working] = host.now
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"].startswith("Department size: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])

    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], False)
    autopilot.tick()  # the autopilot sees the answer: the seven days start here

    assert ledger.get_work("P", request["id"])["state"] == "declined"
    assert autopilot.departments("P")[1]["slots"] == 1
    host.now += DECLINED_SECONDS - 1
    host.activity[working] = host.now
    autopilot.tick()
    assert open_agent_actions(ledger) == []
    host.now += 1
    host.activity[working] = host.now
    autopilot.tick()
    assert len(open_agent_actions(ledger)) == 1  # the same work still waits, so the autopilot asks again


def test_an_idle_department_asks_the_owner_before_it_gets_smaller_and_grows_back_without_a_request(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c0", "Build 0")
    ledger.transition("P", "riley", "r0", first["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.set_size("P", "riley", "size-e", "engineering", 2)  # the owner approves two agents
    autopilot.set_size("P", "riley", "size-p", "planning", 1)
    autopilot.tick()  # one build works, so one of the two agents of engineering is free
    working = f"gf-{first['id']}"

    host.now += IDLE_SECONDS
    host.activity[working] = host.now
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"] == "Department size: remove one agent from Engineering")
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])
    assert open_agent_actions(ledger) == [(request["id"], "riley", (
        "Remove one agent from Engineering? No work waited for 24 hours. Engineering then runs 1 agent at one time, "
        "not 2. The factory adds the agent again by itself when work waits."))]
    assert autopilot.departments("P")[1]["slots"] == 2  # the size waits for the owner

    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], True)

    planning, engineering, _ = autopilot.departments("P")
    assert (engineering["slots"], engineering["approved"], engineering["request"]) == (1, 2, None)
    assert engineering["note"] == "The factory lowered Engineering from 2 to 1 agents: no work waited."
    assert (planning["slots"], planning["note"]) == (1, "")  # never below one, so no request for planning

    second = ledger.capture("P", "riley", "c1", "Build 1")
    ledger.transition("P", "riley", "r1", second["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    autopilot.tick()  # the second build waits, so the size goes back up at once
    autopilot.tick()

    engineering = autopilot.departments("P")[1]
    assert (engineering["slots"], engineering["approved"]) == (2, 2)
    assert engineering["note"] == "The factory raised Engineering from 1 to 2 agents: work waited."
    assert ("start", f"gf-{second['id']}", "codex") in host.calls
    assert open_agent_actions(ledger) == []  # the owner approved two agents before: no request


def test_work_does_not_wait_for_the_owners_reply_to_a_request_to_remove_an_agent(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c0", "Build 0")
    ledger.transition("P", "riley", "r0", first["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.set_size("P", "riley", "size-e", "engineering", 3)  # the owner approves three agents
    working = f"gf-{first['id']}"
    for decision in ("d1", None):  # the owner approves the first request, 3 to 2; the second, 2 to 1, stays open
        autopilot.tick()
        host.now += IDLE_SECONDS
        host.activity[working] = host.now
        autopilot.tick()
        request = next(w for w in ledger.list_work("P") if w["state"] == "discovery")
        action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])
        if decision:
            autopilot.decide("P", request["id"], action["id"], "riley", decision, request["version"], action["version"], True)
    assert (autopilot.departments("P")[1]["slots"], autopilot.departments("P")[1]["approved"]) == (2, 3)

    second = ledger.capture("P", "riley", "c1", "Build 1")
    third = ledger.capture("P", "riley", "c2", "Build 2")
    for n, item in enumerate((second, third), start=1):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    autopilot.tick()  # the second build takes the free agent, and the third build waits: the size goes up at once
    autopilot.tick()

    assert autopilot.departments("P")[1]["slots"] == 3
    assert f"gf-{third['id']}" in [call[1] for call in host.calls if call[0] == "start"]
    assert len(open_agent_actions(ledger)) == 1  # the request to remove an agent is still open


def test_a_size_that_the_owner_sets_by_hand_becomes_the_approved_size(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    Workflow(ledger).register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.set_size("P", "riley", "size-1", "engineering", 3)

    autopilot.set_size("P", "riley", "size-2", "engineering", 2)  # the size 3 does not stay approved

    engineering = autopilot.departments("P")[1]
    assert (engineering["slots"], engineering["approved"]) == (2, 2)


def test_when_the_whole_factory_is_full_the_request_asks_for_a_higher_total(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)  # engineering has no size of its own: only the total limits it
    autopilot.tick()
    working = f"gf-{builds[0]['id']}"

    monkeypatch.setattr(autopilot_module, "MAX_SESSIONS_LIMIT", 1)  # the total is at the limit of the board
    host.now += SHORT_SECONDS
    host.activity[working] = host.now
    autopilot.tick()
    assert open_agent_actions(ledger) == []  # the autopilot never asks for more than the board allows

    monkeypatch.setattr(autopilot_module, "MAX_SESSIONS_LIMIT", 6)
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"].startswith("Department size: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])
    assert action["body"] == ("Add one agent to the factory? 1 item waits for Engineering. The factory is at its total "
                              "of 1 agent at one time, so the total goes up to 2. This raises the cost of agent runs.")

    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], True)

    assert autopilot.settings("P")["max_sessions"] == 2
    assert autopilot.departments("P")[1]["slots"] is None


def test_a_full_department_in_a_full_factory_asks_for_its_size_and_the_total_in_one_request(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    workflow = Workflow(ledger)
    workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    workflow.set_capacity("P", "admin", "capacity", "engineering", 1)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.now += SHORT_SECONDS
    host.activity[f"gf-{builds[0]['id']}"] = host.now
    autopilot.tick()
    request = next(w for w in ledger.list_work("P") if w["title"].startswith("Department size: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == request["id"])
    assert action["body"] == ("Add one agent to Engineering? 1 item waits. The factory is at its total of 1 agent at one "
                              "time, so the total goes up to 2 also. This raises the cost of agent runs.")

    autopilot.decide("P", request["id"], action["id"], "riley", "d1", request["version"], action["version"], True)

    assert autopilot.settings("P")["max_sessions"] == 2
    assert autopilot.departments("P")[1]["slots"] == 2


def test_the_size_of_a_department_does_not_change_while_the_autopilot_is_off(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    builds = [ledger.capture("P", "riley", f"c{n}", f"Build {n}") for n in range(2)]
    for n, item in enumerate(builds):
        ledger.transition("P", "riley", f"r{n}", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    Workflow(ledger).register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    autopilot.set_size("P", "riley", "size-e", "engineering", 1)
    autopilot.set_size("P", "riley", "size-p", "planning", 2)
    autopilot.tick()  # one build works and one waits: engineering is short and planning is idle
    autopilot.save_settings("P", "riley", "s2", False, 3)

    host.now += max(SHORT_SECONDS, IDLE_SECONDS)
    host.activity[f"gf-{builds[0]['id']}"] = host.now
    autopilot.tick()

    assert open_agent_actions(ledger) == []
    assert [d["slots"] for d in autopilot.departments("P")] == [2, 1, None]


def test_the_host_counts_only_the_newest_run_of_each_check(tmp_path):
    # GF-566, 2026-12-05: the check "pr title" failed, the agent corrected the pull request text, and the check ran
    # again and passed on the same commit. GitHub's rollup kept the old failed run and said FAILURE, so the board sent
    # the build back three times for a check that passed.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    (tmp_path / "gemba-worktrees" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7" / "branch").write_text("fix/retry-loop")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # This gh gives the number 7 for "pr view", and applies the -q filter of "api graphql" to the file rollup.json
    # with jq, as the real gh does with its own jq.
    jq = shutil.which("jq") or pytest.skip("jq is not installed")
    (bin_dir / "gh").write_text(f"#!{sys.executable}\nimport subprocess, sys\nargs = sys.argv[1:]\n"
                                "if args[:2] == ['pr', 'view']:\n    print(7)\nelse:\n"
                                f"    subprocess.run(['{jq}', args[args.index('-q') + 1], '{tmp_path}/rollup.json'], check=True)\n")
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "pr-state gf-7"}

    def pr_state(rollup_state, runs, more_pages=False):
        # Each run is (run id, check name, conclusion), or (run id, check name, conclusion, workflow id).
        nodes = [{"name": run[1], "conclusion": run[2], "databaseId": run[0],
                  "checkSuite": {"app": {"databaseId": 15368}, "workflowRun": {"workflow": {"databaseId": (run + (1,))[3]}}}}
                 for run in runs]
        rollup = {"state": rollup_state, "contexts": {"pageInfo": {"hasNextPage": more_pages}, "nodes": nodes}}
        (tmp_path / "rollup.json").write_text(json.dumps({"data": {"repository": {"pullRequest": {
            "url": "https://x/pull/7", "state": "OPEN", "mergeable": "MERGEABLE", "isInMergeQueue": False,
            "commits": {"nodes": [{"commit": {"statusCheckRollup": rollup}}]}}}}}))
        out = subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout
        state = json.loads(out)
        return state["checks"], state["failed"]

    # The second run of "pr title" passed: the old failed run does not count.
    assert pr_state("FAILURE", [(1, "pr title", "FAILURE"), (2, "pr title", "SUCCESS"), (3, "go test", "SUCCESS")]) == (
        "SUCCESS", [])
    # The second run still runs: the board waits for it.
    assert pr_state("FAILURE", [(1, "pr title", "FAILURE"), (2, "pr title", None), (3, "go test", "SUCCESS")]) == (
        "PENDING", [])
    # The newest run failed: the check failed.
    assert pr_state("FAILURE", [(1, "pr title", "SUCCESS"), (2, "pr title", "FAILURE"), (3, "go test", "SUCCESS")]) == (
        "FAILURE", ["pr title"])
    # A cancelled run is not a pass: GitHub's state stays.
    assert pr_state("FAILURE", [(1, "pr title", "SUCCESS"), (3, "go test", "CANCELLED")]) == ("FAILURE", [])
    assert pr_state("SUCCESS", [(1, "pr title", "SUCCESS")]) == ("SUCCESS", [])
    # Two workflows each have a job "lint": they are two checks, and the failure of one counts.
    assert pr_state("FAILURE", [(5, "lint", "FAILURE", 1), (6, "lint", "SUCCESS", 2)]) == ("FAILURE", ["lint"])
    # A new text skips the job "go test" that failed on the push: the failure still counts.
    assert pr_state("FAILURE", [(10, "go test", "FAILURE"), (11, "pr title", "SUCCESS"), (12, "go test", "SKIPPED")]) == (
        "FAILURE", ["go test"])
    # The board did not see each check (none, or more than one page): GitHub's state stays.
    assert pr_state("FAILURE", []) == ("FAILURE", [])
    assert pr_state("FAILURE", [(1, "pr title", "FAILURE"), (2, "pr title", "SUCCESS")], more_pages=True) == (
        "FAILURE", [])


def test_the_host_queues_a_pull_request_and_merges_it_where_the_work_branch_has_no_queue(tmp_path):
    # Demo does not allow auto-merge, and gh pr merge asks for it on a branch with a merge queue (2026-11-09: no
    # pull request was ever queued). The host adds the pull request to the queue directly instead.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    (tmp_path / "gemba-worktrees" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7" / "branch").write_text("fix/retry-loop")
    (tmp_path / "gemba-sessions" / "gf-7" / "base").write_text("dev")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # This gh answers the question "has the work branch a merge queue?" with the content of the file `queue`.
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
                                f'case "$*" in *mergeQueue*) cat {tmp_path}/queue;; "pr view"*) echo PR_node_7;; esac\n')
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "enqueue gf-7"}

    (tmp_path / "queue").write_text("MQ_1\n")
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)

    log = (tmp_path / "gh.log").read_text()
    assert "-F branch=dev" in log and "pr view fix/retry-loop --json id -q .id" in log
    assert "api graphql -F id=PR_node_7 -f query=" in log and "enqueuePullRequest" in log
    assert "pr merge" not in log

    # A private repository on GitHub's free plan has no merge queue (the test repository of 2026-11-28).
    (tmp_path / "queue").write_text("\n")
    (tmp_path / "gh.log").unlink()
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)

    log = (tmp_path / "gh.log").read_text()
    assert log.splitlines()[-1] == "pr merge fix/retry-loop --squash"
    assert "enqueuePullRequest" not in log


def test_a_publish_that_fails_after_the_push_says_that_the_branch_is_on_github(tmp_path):
    # The board's alert shows the end of stderr. A failure after the push must end with the line that says the branch is
    # on GitHub. A failed push must not say it, because the branch is not there.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    (tmp_path / "gemba-worktrees" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7" / "base").write_text("dev")
    (tmp_path / "gemba-sessions" / "gf-7" / "branch").write_text("fix/retry-loop")
    (tmp_path / "gemba-sessions" / "gf-7" / "pr.md").write_text("fix(proxy): Stop the retry loop\n\nThe retry loop stops.\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # The stand-ins fail at the step that FAIL_AT names: push, or patch (the update of the pull request text).
    (bin_dir / "git").write_text("""#!/bin/sh
case "$*" in
  *rev-list*) echo 0123abc ;;
  *" push "*) if [ "$FAIL_AT" = push ]; then echo "fatal: the remote rejected the branch" >&2; exit 1; fi ;;
esac
""")
    (bin_dir / "gh").write_text("""#!/bin/sh
case "$*" in
  "pr view"*"--json state"*) echo OPEN ;;
  "pr view"*"--json url"*) echo https://github.com/example/project/pull/7 ;;
  "api -X PATCH"*) if [ "$FAIL_AT" = patch ]; then echo "gh: not posted." >&2; exit 1; fi ;;
esac
""")
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "publish gf-7"}
    on_github = "The branch is on GitHub, but its pull request was not opened or updated."

    # The push fails: the branch is not on GitHub, so the line is not printed.
    push_failed = subprocess.run(["bash", str(script)], env={**env, "FAIL_AT": "push"}, capture_output=True, text=True)
    assert push_failed.returncode != 0 and on_github not in push_failed.stderr

    # The push passes, and the pull request text is not updated: the line ends stderr.
    patch_failed = subprocess.run(["bash", str(script)], env={**env, "FAIL_AT": "patch"}, capture_output=True, text=True)
    assert patch_failed.returncode != 0 and "gh: not posted." in patch_failed.stderr
    assert patch_failed.stderr.splitlines()[-1] == on_github

    # Every step passes: the address of the pull request is printed, and the line is not.
    published = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, check=True)
    assert published.stdout == "https://github.com/example/project/pull/7\n" and on_github not in published.stderr


def test_the_host_publishes_a_build_to_a_new_branch_when_a_pull_request_or_another_session_has_the_name(tmp_path):
    # A merged pull request deletes its branch. The host then gave the build GF-570 the branch name of the merged
    # pull request of GF-566, took that pull request as the publication, and the reviewed commits were lost.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    merged = "docs/reports-record-the-prompt-cache-replay-with"
    (tmp_path / ".profile").write_text("")
    for session in ("gf-7", "gf-8"):
        (tmp_path / "gemba-worktrees" / session).mkdir(parents=True)
        (tmp_path / "gemba-sessions" / session).mkdir(parents=True)
        (tmp_path / "gemba-sessions" / session / "base").write_text("main")
        (tmp_path / "gemba-sessions" / session / "pr.md").write_text(
            "docs(reports): record the prompt cache replay with eight context checkpoints\n\nThe text.\n")
    # gemba-session puts ~/.local/bin first on its PATH, so a tool that the host has installed cannot replace a stand-in.
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    # This git has one commit to publish and no remote branch.
    (bin_dir / "git").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/git.log\n'
                                 'case "$*" in *rev-list*|*" log "*) echo 1a2b3c;; *ls-remote*) exit 2;;'
                                 ' *rev-parse*) exit 1;; esac\n')
    # This gh has one pull request: number 1279, merged, with the head `merged`. It opens each new one as 1300.
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
                                'case "$*" in\n'
                                f'  "pr list --head {merged} --state all"*) echo 1279;;\n'
                                f'  "pr view {merged} --json state"*) echo MERGED;;\n'
                                f'  "pr view {merged} --json url"*) echo https://github.com/owner/repo/pull/1279;;\n'
                                '  "pr view"*) exit 1;;\n'
                                '  "pr create"*) echo https://github.com/owner/repo/pull/1300;;\n'
                                'esac\n')
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    # The name of gf-7 is the head of the merged pull request.
    first = subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "publish gf-7"},
                           check=True, capture_output=True, text=True)
    # The name of gf-8 is that head too, and gf-7 recorded the next name. No pull request has the next name.
    second = subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "publish gf-8"},
                            check=True, capture_output=True, text=True)

    assert (tmp_path / "gemba-sessions" / "gf-7" / "branch").read_text() == merged + "-2\n"
    assert (tmp_path / "gemba-sessions" / "gf-8" / "branch").read_text() == merged + "-3\n"
    git_log = (tmp_path / "git.log").read_text()
    gh_log = (tmp_path / "gh.log").read_text()
    assert f"push -q origin HEAD:refs/heads/{merged}-2\n" in git_log
    assert f"push -q origin HEAD:refs/heads/{merged}-3\n" in git_log
    assert f"pr create --base main --head {merged}-2 --title" in gh_log
    assert f"pr create --base main --head {merged}-3 --title" in gh_log
    assert first.stdout == second.stdout == "https://github.com/owner/repo/pull/1300\n"


def test_the_host_publishes_the_next_build_of_an_item_whose_first_pull_request_merged_to_a_new_branch(tmp_path):
    # GF-294 came back after its pull request merged. The host took that pull request as the publication of the
    # second build, the board closed the item as merged, and the reviewed commits were lost.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    for session, recorded in (("gf-7", "fix/retry-loop"), ("gf-8", "fix/other-change")):
        (tmp_path / "gemba-worktrees" / session).mkdir(parents=True)
        (tmp_path / "gemba-sessions" / session).mkdir(parents=True)
        (tmp_path / "gemba-sessions" / session / "base").write_text("main")
        (tmp_path / "gemba-sessions" / session / "pr.md").write_text("fix: retry loop\n\nThe text.\n")
        (tmp_path / "gemba-sessions" / session / "branch").write_text(recorded + "\n")
    # gemba-session puts ~/.local/bin first on its PATH, so a tool that the host has installed cannot replace a stand-in.
    bin_dir = tmp_path / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    # This git has HEAD 1a2b3c, one commit beyond the base, and no remote branch.
    (bin_dir / "git").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/git.log\n'
                                 'case "$*" in *rev-list*|*" log "*|*"rev-parse HEAD") echo 1a2b3c;;'
                                 ' *ls-remote*) exit 2;; *rev-parse*) exit 1;; esac\n')
    # This gh has two merged pull requests. Number 1263 merged an earlier commit of gf-7. Number 1264 merged
    # the HEAD of gf-8. It opens each new pull request as 1300.
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
                                'case "$*" in\n'
                                '  "pr view fix/retry-loop --json headRefOid,state"*) echo 0a0b0c;;\n'
                                '  "pr list --head fix/retry-loop --state all"*) echo 1263;;\n'
                                '  "pr view fix/other-change --json headRefOid,state"*) echo 1a2b3c;;\n'
                                '  "pr view fix/other-change --json state"*) echo MERGED;;\n'
                                '  "pr view fix/other-change --json url"*) echo https://github.com/owner/repo/pull/1264;;\n'
                                '  "pr view"*) exit 1;;\n'
                                '  "pr create"*) echo https://github.com/owner/repo/pull/1300;;\n'
                                'esac\n')
    (bin_dir / "git").chmod(0o755)
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    # gf-7 is a second build: its recorded pull request merged another commit.
    second_build = subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "publish gf-7"},
                                  check=True, capture_output=True, text=True)
    # gf-8 is a retry: its recorded pull request merged its own HEAD.
    retry = subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "publish gf-8"},
                           check=True, capture_output=True, text=True)

    git_log = (tmp_path / "git.log").read_text()
    assert (tmp_path / "gemba-sessions" / "gf-7" / "branch").read_text() == "fix/retry-loop-2\n"
    assert "push -q origin HEAD:refs/heads/fix/retry-loop-2\n" in git_log
    assert "pr create --base main --head fix/retry-loop-2 --title" in (tmp_path / "gh.log").read_text()
    assert second_build.stdout == "https://github.com/owner/repo/pull/1300\n"
    assert (tmp_path / "gemba-sessions" / "gf-8" / "branch").read_text() == "fix/other-change\n"
    assert git_log.count("push") == 1
    assert retry.stdout == "https://github.com/owner/repo/pull/1264\n"


def test_the_host_closes_the_open_pull_request_of_a_build_and_does_nothing_for_a_build_never_published(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    (tmp_path / "gemba-worktrees" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-8").mkdir(parents=True)
    (tmp_path / "gemba-sessions" / "gf-7" / "branch").write_text("fix/retry-loop")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # This gh says that each pull request is open.
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\ncase "$*" in "pr view"*) echo OPEN;; esac\n')
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin"}

    subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "close-pr gf-7"}, check=True, capture_output=True)
    subprocess.run(["bash", str(script)], env={**env, "SSH_ORIGINAL_COMMAND": "close-pr gf-8"}, check=True, capture_output=True)

    assert (tmp_path / "gh.log").read_text().splitlines() == ["pr view fix/retry-loop --json state -q .state",
                                                             "pr close fix/retry-loop"]


def test_the_host_lists_the_published_branches_of_the_asked_repository_only(tmp_path):
    # The board gives each open pull request that it did not publish a review item. A branch that the board published
    # in another repository must not hide a pull request of this one.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    for session, repository, branch in (("gf-7", "example/project", "fix/retry-loop"), ("gf-8", "owner/other", "fix/typo")):
        folder = tmp_path / "gemba-sessions" / session
        folder.mkdir(parents=True)
        (folder / "repository").write_text(repository + "\n")
        (folder / "branch").write_text(branch + "\n")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/gh.log\necho "[]"\n')
    (bin_dir / "gh").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "open-prs owner/other"}

    listed = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)

    assert listed == {"open": [], "published": ["fix/typo"]}
    assert (tmp_path / "gh.log").read_text().startswith("pr list --repo owner/other ")


def test_an_old_claude_reading_is_read_again_with_a_short_turn_and_a_fresh_one_is_kept(tmp_path):
    # 2026-11-10: after a re-login to a new account, the old account's 93% held Claude at the ceiling for days,
    # because only a running Claude session's status line wrote the reading.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    usage_file = tmp_path / ".gemba" / "claude-usage.json"
    usage_file.parent.mkdir()
    old = {"at": time.time() - 16 * 3600, "session": "s1", "seven_day": {"used_percentage": 93, "resets_at": 1794549600}}
    usage_file.write_text(json.dumps(old))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
        "five_hour": {"utilization": 0.123, "resetsAt": 1794380000}, "seven_day": {"utilization": 0, "resetsAt": 1794646800}}}}
    (bin_dir / "claude").write_text(f"#!/bin/sh\necho \"$@\" >> {tmp_path}/claude.log\n"
                                    f"echo '{{\"type\":\"system\"}}'\necho '{json.dumps(event)}'\n")
    (bin_dir / "claude").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "usage"}

    first = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)
    second = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)

    assert first["claude"]["five_hour"] == {"used_percentage": 12.3, "resets_at": 1794380000}
    assert first["claude"]["seven_day"] == {"used_percentage": 0, "resets_at": 1794646800}
    assert json.loads(usage_file.read_text()) == first["claude"]   # saved for the next read
    assert second["claude"] == first["claude"]                      # fresh now: no second turn
    [call] = (tmp_path / "claude.log").read_text().splitlines()
    assert call.startswith("-p ok --model haiku --setting-sources  --strict-mcp-config")


def test_the_host_reads_the_plan_use_of_opencode_from_the_usage_service_with_the_key_of_opencode(tmp_path):
    # The key of OpenCode can read the use of the plan.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    credentials = [{"active": False, "value": {"type": "key", "key": "old-key"}},  # what opencode auth export prints
                   {"active": True, "value": {"type": "key", "key": "key-in-use"}}]
    usage = {"usage": {"rolling": {"status": "ok", "percent": 12, "resetsAt": "2026-11-09T10:13:20.000Z"},
                       "weekly": {"status": "ok", "percent": 40, "resetsAt": "2026-11-12T12:20:00.000Z"},
                       "monthly": {"status": "ok", "percent": 64, "resetsAt": "2026-11-28T04:13:20.000Z"}}}
    (bin_dir / "opencode").write_text(f"#!/bin/sh\necho '{json.dumps(credentials)}'\n")
    # The stand-in for curl answers only when the key in use arrives on its standard input.
    (bin_dir / "curl").write_text(f"#!/bin/sh\ngrep -q 'Bearer key-in-use' && echo '{json.dumps(usage)}'\n")
    (bin_dir / "opencode").chmod(0o755)
    (bin_dir / "curl").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "usage"}

    report = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)["opencode"]

    assert report["five_hour"] == {"used_percentage": 12, "resets_at": 1794219200}
    assert report["seven_day"] == {"used_percentage": 40, "resets_at": 1794486000}
    assert report["month"] == {"used_percentage": 64, "resets_at": 1795839200}


def test_the_host_counts_the_plan_use_of_opencode_from_its_records_when_the_usage_service_gives_no_answer(tmp_path):
    # When a tool cannot tell how much of its plan is used, the board must count it.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    tokens = {"input": 1_000_000, "output": 500_000, "reasoning": 500_000, "cache": {"read": 2_000_000, "write": 250_000}}
    records = {"models": [{"model": {"providerID": "opencode-go", "id": "moon-3-flash"}, "tokens": tokens},
                          {"model": {"providerID": "opencode", "id": "beam-free"}, "tokens": tokens}]}  # a free model
    # The prices are dollars for each million tokens. The plan gives Moon 3 Flash 20 dollars for a month.
    prices = {"data": [{"id": "moon-3-flash", "go": {"monthly_usage": {"go": 20}},
                        "cost": {"text": {"input": {"price": 1, "cache": {"read": 0.5, "write": {"5m": 3, "1h": 4}}},
                                          "output": {"price": 2}}}},
                       {"id": "beam-free", "go": {"monthly_usage": None},
                        "cost": {"text": {"input": {"price": 0}, "output": {"price": 0}}}}]}
    # OpenCode has no key here, so the script cannot ask the usage service.
    (bin_dir / "opencode").write_text(f"#!/bin/sh\n[ \"$1\" = stats ] && echo '{json.dumps(records)}' || echo '[]'\n")
    (bin_dir / "curl").write_text(f"#!/bin/sh\necho '{json.dumps(prices)}'\n")
    (bin_dir / "opencode").chmod(0o755)
    (bin_dir / "curl").chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "usage"}

    report = json.loads(subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True, text=True).stdout)["opencode"]

    # 1 dollar of input, 2 dollars of output and reasoning, 1 dollar of cache reads, and 1 dollar of cache writes at
    # the highest of their prices: 5 of the 20 dollars. The stand-in gives the same records for the week, and a week
    # has half of the month.
    assert report["month"]["used_percentage"] == 25
    assert report["seven_day"]["used_percentage"] == 50
    assert "five_hour" not in report  # the records are for whole days
    monday = report["seven_day"]["resets_at"]
    assert time.gmtime(monday).tm_wday == 0 and monday % 86400 == 0 and 0 < monday - time.time() <= 7 * 86400


def test_an_open_pull_request_gets_one_review_item_whose_build_reviews_it_and_closes_it(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    url = "https://github.com/example/project/pull/1068"
    host.pull_requests = {"published": ["fix/retry-loop"], "open": [
        dict(number=1068, title="fix(proxy): bound the scans", url=url, headRefName="fix/365-scan-budget",
             headRefOid="a" * 40, author={"login": "a-contributor"}),
        dict(number=1070, title="fix(proxy): stop the retry loop", url="https://github.com/example/project/pull/1070",
             headRefName="fix/retry-loop", headRefOid="b" * 40, author={"login": "riley"}),  # the board published it
        dict(number=357, title="canary: this pull request must stay red", url="https://github.com/example/project/pull/357",
             headRefName="canary/must-stay-red", headRefOid="c" * 40, author={"login": "riley"}),
    ]}

    autopilot.tick()
    autopilot.tick()  # the second tick finds the item and adds none

    [item] = ledger.list_work("P")
    assert (item["title"], item["origin"], item["owner"]) == ("Review PR #1068: fix(proxy): bound the scans",
                                                              f"{url}/commits/{'a' * 40}", "riley")

    ledger.transition("P", "riley", "r1", item["id"], item["version"], "ready", owner="riley",
                      acceptance="The pull request has a maintainer's review", plan=PLAN)
    autopilot.tick()
    build = f"gf-{item['id']}"
    assert host.calls[-1] == ("start", build, "claude")
    assert "Review this pull request as the repository's maintainer" in host.prompts[build]

    host.reports[build] = {"status": "done", "summary": "Approved it and put it in the merge queue.", "at": host.now}
    autopilot.tick()
    assert ledger.get_work("P", item["id"])["state"] == "done"
    assert not any(call[0] in ("publish", "merge-pr") or call[1].endswith("-review") for call in host.calls)

    autopilot.tick()  # the same commit gets no second review
    assert len(ledger.list_work("P")) == 1
    host.pull_requests["open"][0]["headRefOid"] = "d" * 40  # the contributor pushed the requested changes
    autopilot.tick()
    again = max(ledger.list_work("P"), key=lambda w: w["id"])
    assert (again["id"] != item["id"], again["origin"], again["state"]) == (True, f"{url}/commits/{'d' * 40}", "needs_triage")
    assert "It was reviewed before" in again["detail"]

    host.pull_requests["open"].pop(0)  # the pull request merged before its new review started
    autopilot.tick()
    assert ledger.get_work("P", again["id"])["state"] == "declined"


def test_the_board_merges_the_reviewed_commit_of_a_pull_request_that_its_review_approves(tmp_path):
    # The session's own tool refused gh pr merge (GF-611, 2026-12-06), so the session reports its verdict and the
    # board merges from the host.
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    url = "https://github.com/example/board/pull/158"
    host.pull_requests = {"published": [], "open": [
        dict(number=158, title="fix(board): keep the filter", url=url, headRefName="fix/keep-the-filter",
             headRefOid="a" * 40, author={"login": "a-contributor"})]}
    autopilot.tick()
    [item] = ledger.list_work("P")
    ledger.transition("P", "riley", "r1", item["id"], item["version"], "ready", owner="riley",
                      acceptance="The pull request has a maintainer's review", plan=PLAN)
    autopilot.tick()
    build = f"gf-{item['id']}"
    assert "the board merges the commit\nthat you reviewed" in host.prompts[build]
    merge = ("merge-pr", "example/board", "158", "a" * 40)

    # The host refuses the merge: the session gets the refusal and stays at work, and the item stays open.
    host.merge_error = "pull request 158 of example/board is not merged: its checks are PENDING, not SUCCESS"
    host.reports[build] = {"status": "done", "summary": "Approved it.", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls[-2] == merge
    assert host.calls[-1][:2] == ("send", build) and "its checks are PENDING, not SUCCESS" in host.calls[-1][2]
    session = next(s for s in autopilot.sessions("P", item["id"]) if s["purpose"] == "build")
    assert session["state"] == "working" and ledger.get_work("P", item["id"])["state"] == "active"

    # The checks passed and the session approves again: the board merges and the item is done.
    host.merge_error = None
    host.now += 60
    host.reports[build] = {"status": "done", "summary": "The checks pass now.", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert host.calls.count(merge) == 2
    assert ledger.get_work("P", item["id"])["state"] == "done"


def test_the_board_does_not_merge_a_pull_request_whose_review_asks_for_changes(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    host.pull_requests = {"published": [], "open": [
        dict(number=158, title="fix(board): keep the filter", url="https://github.com/example/board/pull/158",
             headRefName="fix/keep-the-filter", headRefOid="a" * 40, author={"login": "a-contributor"})]}
    autopilot.tick()
    [item] = ledger.list_work("P")
    ledger.transition("P", "riley", "r1", item["id"], item["version"], "ready", owner="riley",
                      acceptance="The pull request has a maintainer's review", plan=PLAN)
    autopilot.tick()

    host.reports[f"gf-{item['id']}"] = {"status": "done", "summary": "Asked for a test.", "verdict": "changes", "at": host.now}
    autopilot.tick()

    assert not any(call[0] == "merge-pr" for call in host.calls)
    assert ledger.get_work("P", item["id"])["state"] == "done"


def test_the_host_merges_a_reviewed_pull_request_only_at_the_reviewed_commit(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    # This gh answers the question about the pull request with the file `pr`: its state, head commit, mergeable
    # state, check state and work branch. It answers "has the work branch a merge queue?" with the file `queue`.
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n'
                                f'case "$*" in *headRefOid*) cat {tmp_path}/pr;; *mergeQueue*) cat {tmp_path}/queue;;\n'
                                f'"pr view"*) echo PR_node_158;; esac\n')
    (bin_dir / "gh").chmod(0o755)
    reviewed = "a" * 40
    env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin",
           "SSH_ORIGINAL_COMMAND": f"merge-pr example/board 158 {reviewed}"}

    # No merge queue: a squash merge that GitHub does only while the reviewed commit is the head.
    (tmp_path / "pr").write_text(f"OPEN {reviewed} MERGEABLE SUCCESS main\n")
    (tmp_path / "queue").write_text("\n")
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)
    log = (tmp_path / "gh.log").read_text()
    assert "-F branch=main" in log
    assert log.splitlines()[-1] == f"pr merge 158 --squash --match-head-commit {reviewed}"

    # A merge queue: the pull request goes into the queue, also only at the reviewed commit.
    (tmp_path / "queue").write_text("MQ_1\n")
    (tmp_path / "gh.log").unlink()
    subprocess.run(["bash", str(script)], env=env, check=True, capture_output=True)
    log = (tmp_path / "gh.log").read_text()
    assert "api graphql -F id=PR_node_158 -f query=" in log and "enqueuePullRequest" in log
    assert log.splitlines()[-1].endswith(f"-f head={reviewed}")
    assert "pr merge" not in log

    # The contributor pushed after the review, or the checks failed: the host merges nothing.
    for pr, refusal in ((f"OPEN {'b' * 40} MERGEABLE SUCCESS main", f"its head commit is now {'b' * 40}"),
                        (f"OPEN {reviewed} MERGEABLE FAILURE main", "its checks are FAILURE, not SUCCESS")):
        (tmp_path / "pr").write_text(pr + "\n")
        (tmp_path / "gh.log").unlink()
        refused = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True)
        assert refused.returncode == 1 and refusal in refused.stderr
        assert "pr merge" not in (tmp_path / "gh.log").read_text()
        assert "enqueuePullRequest" not in (tmp_path / "gh.log").read_text()


def test_the_agents_gh_refuses_a_comment_that_sounds_like_a_bot_and_passes_a_plain_one(tmp_path):
    guard = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gh"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" >> {tmp_path}/gh.log\n')
    (bin_dir / "gh").chmod(0o755)
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}

    bot = subprocess.run([sys.executable, str(guard), "pr", "comment", "5", "--body",
                          "## Summary\nGreat question! \U0001F389 Let me delve in \u2014 here it is."],
                         env=env, capture_output=True, text=True)
    plain = subprocess.run([sys.executable, str(guard), "pr", "review", "5", "--approve", "--body-file", "-"],
                           input="Thanks, this looks right. Merging it.", env=env, capture_output=True, text=True)
    discussion = subprocess.run([sys.executable, str(guard), "api", "graphql", "-f", "body=I hope this helps!",
                                 "-f", "query=mutation($body: String!) { addDiscussionComment(...) }"],
                                env=env, capture_output=True, text=True)

    assert bot.returncode == 1
    assert 'an em dash, "delve", "great question", an emoji, a heading.' in bot.stderr
    assert plain.returncode == 0
    issue = subprocess.run([sys.executable, str(guard), "issue", "create", "-t", "Proxy fails", "-b", "Great question — see below."],
                           env=env, capture_output=True, text=True)
    assert discussion.returncode == 1 and '"i hope this helps"' in discussion.stderr
    assert issue.returncode == 1 and 'an em dash, "great question".' in issue.stderr
    assert (tmp_path / "gh.log").read_text() == "pr review 5 --approve --body Thanks, this looks right. Merging it.\n"


def test_free_model_asks_opencode_with_no_tools_in_an_empty_folder(tmp_path):
    host = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host"
    wrapper = host / "free-model"
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    fake = tmp_path / ".local" / "bin" / "opencode"
    fake.write_text(f'#!/bin/sh\necho "$PWD $(ls -A | wc -l | tr -d " ") $*" > {tmp_path}/opencode.log\n')
    fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}

    asked = subprocess.run([str(wrapper), "deepseek", "Summarize the log."], cwd=host, env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True)
    unknown = subprocess.run([str(wrapper), "gpt", "Summarize the log."], env=env, capture_output=True, text=True)

    assert asked.returncode == 0, asked.stderr
    folder, files, command = (tmp_path / "opencode.log").read_text().split(" ", 2)
    assert folder != str(host) and files == "0"
    assert command == "run --agent small -m opencode/deepseek-v4.1-flash-free#max Summarize the log.\n"
    assert json.loads((host / "opencode.json").read_text())["agent"]["small"]["permission"] == {"*": "deny", "read": "allow", "external_directory": "deny"}
    assert unknown.returncode == 2 and "usage: free-model deepseek" in unknown.stderr


def test_the_factory_lead_asks_the_next_cheap_model_when_a_model_does_not_answer(tmp_path):
    # The service removed the free model of the lead on 2026-11-30, and Talk to the factory gave no answer.
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    (tmp_path / ".local" / "bin").mkdir(parents=True)
    fake = tmp_path / ".local" / "bin" / "opencode"
    # The stand-in for opencode records the folder, the agent, the model and the prompt. The free model fails, each
    # other model answers.
    # The call is: opencode run --standalone --agent lead -m <model> ... A private server reads the board's own
    # agent file, which OPENCODE_CONFIG names, so the user's OpenCode needs no agent "lead".
    fake.write_text(f'#!/bin/sh\necho "$PWD $4 $6 $(cat)" >> {tmp_path}/opencode.log\n'
                    f'echo "$2 $OPENCODE_CONFIG" > {tmp_path}/opencode.how\n'
                    'case "$6" in *-free*) echo error; exit 1 ;; *) echo "answer of $6" ;; esac\n')
    fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": "chat"}

    chat = subprocess.run(["bash", str(script)], env=env, input="What is in work?", capture_output=True, text=True)

    assert chat.returncode == 0, chat.stderr
    assert chat.stdout == "error\nanswer of opencode-go/hy4-flash#none\n"
    folder = tmp_path / "gemba-chat"
    assert (tmp_path / "opencode.log").read_text() == (f"{folder} lead opencode/hy4-flash-free#none What is in work?\n"
                                                       f"{folder} lead opencode-go/hy4-flash#none What is in work?\n")
    assert (tmp_path / "opencode.how").read_text() == f"--standalone {script.parent / 'opencode.json'}\n"
    # The lead reads the files of the agent container only through the links in its folder.
    assert sorted(path.name for path in folder.iterdir()) == ["repositories", "sessions", "srv", "worktrees"]
    assert (folder / "sessions").readlink() == tmp_path / "gemba-sessions"
    lead = json.loads((script.parent / "opencode.json").read_text())["agent"]["lead"]["permission"]
    assert lead == {"*": "deny", "read": "allow", "grep": "allow", "glob": "allow", "list": "allow",
                    "external_directory": "deny"}


def ready_item(ledger, key, title):
    item = ledger.capture("P", "riley", f"c-{key}", title)
    ledger.transition("P", "riley", f"r-{key}", item["id"], 1, "ready", owner="riley", acceptance="Tests pass", plan=PLAN)
    return item["id"]


def test_a_session_blocked_by_another_item_waits_without_the_owner_and_wakes_when_that_item_is_done(tmp_path):
    # A blocked agent told the owner, and nothing started the work that it waited for.
    ledger = Ledger(tmp_path / "work.sqlite")
    blocked = ready_item(ledger, "a", "Use the renamed check")
    other = ready_item(ledger, "b", "Tidy the docs")
    blocker = ready_item(ledger, "c", "Rename the check")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    assert host.calls == [("start", f"gf-{blocked}", "claude")]

    host.reports[f"gf-{blocked}"] = {"status": "blocked", "summary": "The rename must merge first.",
                                     "blocked_by": [blocker], "at": host.now}
    autopilot.tick()

    waiting = autopilot.sessions("P", blocked)[0]
    assert (waiting["state"], waiting["reason"]) == ("finished", f"Waits for GF-{blocker}")
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0
    assert host.calls[-1] == ("start", f"gf-{blocker}", "claude")  # it goes before the older item

    autopilot._move_work("P", blocker, "active", "done", "Merged")
    autopilot._set(autopilot.sessions("P", blocker)[0]["id"], "closed", "Merged")
    autopilot.tick()

    assert host.calls[-1][:2] == ("send", f"gf-{blocked}") and f"GF-{blocker} is done" in host.calls[-1][2]
    assert autopilot.sessions("P", blocked)[0]["state"] == "working"
    assert ("start", f"gf-{other}", "claude") not in host.calls  # the woken session holds the only slot again


def test_a_session_that_waits_for_a_time_holds_no_slot_and_is_woken_at_that_time(tmp_path):
    # GF-283, 2026-12-03: the board had no wait for a time, so a build slept six days in its session and held a slot.
    ledger = Ledger(tmp_path / "work.sqlite")
    waiting = ready_item(ledger, "a", "Read the comments when the comment period ends")
    other = ready_item(ledger, "b", "Tidy the docs")
    host = FakeHost()
    host.now = datetime(2026, 12, 6, 21, 20, tzinfo=timezone.utc).timestamp()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    assert host.calls == [("start", f"gf-{waiting}", "claude")]

    end = datetime(2026, 12, 8, 21, 20, tzinfo=timezone.utc).timestamp()
    host.reports[f"gf-{waiting}"] = {"status": "blocked", "summary": "The comment period ends in two days.",
                                     "wait_until": end, "at": host.now}
    autopilot.tick()

    session = autopilot.sessions("P", waiting)[0]
    assert (session["state"], session["reason"]) == ("finished", "Waits until 2026-12-08 21:20 UTC")
    assert open_agent_actions(ledger) == [] and pending_pings(ledger) == 0
    assert host.calls[-1] == ("start", f"gf-{other}", "claude")  # the only slot goes to other work

    autopilot._move_work("P", other, "active", "done", "Merged")
    autopilot._set(autopilot.sessions("P", other)[0]["id"], "closed", "Merged")
    host.now = end - 60
    autopilot.tick()
    assert autopilot.sessions("P", waiting)[0]["state"] == "finished"

    host.now = end
    autopilot.tick()
    assert host.calls[-1] == ("send", f"gf-{waiting}", WAIT_OVER.format(branch="dev"))
    assert autopilot.sessions("P", waiting)[0]["state"] == "working"


def test_a_session_that_does_not_report_for_three_hours_is_asked_to_report_then_started_again(tmp_path):
    # GF-283, 2026-12-04: Codex redraws its screen while a command runs, so a session that slept for days never
    # looked quiet to the board.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item}"

    host.now += REPORT_SECONDS
    host.activity[name] = host.now  # the screen changes each second
    autopilot.tick()
    assert host.calls[-1] == ("send", name, ASK_FOR_REPORT)

    host.now += 60
    host.activity[name] = host.now
    host.reports[name] = {"status": "progress", "summary": "The tests run, and they end in an hour.", "at": host.now}
    autopilot.tick()
    host.now += ANSWER_SECONDS
    host.activity[name] = host.now
    autopilot.tick()
    assert not any(call[0] == "resume" for call in host.calls)  # it answered, so it keeps its command

    host.now += REPORT_SECONDS
    host.activity[name] = host.now
    autopilot.tick()
    assert host.calls[-1] == ("send", name, ASK_FOR_REPORT)

    host.now += ANSWER_SECONDS  # no answer: the command hangs, or the agent sleeps
    host.activity[name] = host.now
    autopilot.tick()
    assert host.calls[-1] == ("resume", name, REPORT_RESTART)  # gemba-session resume ends the old command
    session = autopilot.sessions("P", item)[0]
    assert (session["tool"], session["state"], session["reason"]) == ("claude", "working", autopilot_module.RESTARTED)
    assert open_alerts(autopilot) == [] and open_agent_actions(ledger) == []


def test_a_blocked_report_drops_a_plan_wait_that_would_hold_both_items_for_ever(tmp_path):
    # The build of the first item needs the second. The second's plan named the first only as background, so the
    # board recorded that the second waits for the first, and no session could start on the second.
    ledger = Ledger(tmp_path / "work.sqlite")
    build = ready_item(ledger, "a", "Land the installer change")
    limit = ready_item(ledger, "b", "Raise the size limit of the installer")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    assert host.calls == [("start", f"gf-{build}", "claude")]
    assert autopilot._add_blockers("P", limit, [build]) == [build]

    host.reports[f"gf-{build}"] = {"status": "blocked", "summary": "The size limit must go up first.",
                                   "blocked_by": [limit], "request": REQUEST, "at": host.now}
    autopilot.tick()

    waiting = autopilot.sessions("P", build)[0]
    assert (waiting["state"], waiting["reason"]) == ("finished", f"Waits for GF-{limit}")
    assert open_agent_actions(ledger) == []
    assert autopilot._waiting_items("P") == set()
    assert host.calls[-1] == ("start", f"gf-{limit}", "claude")


def test_a_plan_wait_approved_after_a_blocked_report_does_not_hold_both_items_for_ever(tmp_path):
    # GF-258, 2026-12-02: the sessions of GF-260 and GF-261 waited for GF-258. Later the plan of GF-258 named them as
    # work that waits for it, the board recorded that GF-258 waits for them, and no item started for thirteen hours.
    ledger = Ledger(tmp_path / "work.sqlite")
    later = ready_item(ledger, "a", "Run the experiments on the recordings")
    recordings = ready_item(ledger, "b", "Make the recordings")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    assert host.calls == [("start", f"gf-{later}", "claude")]
    host.reports[f"gf-{later}"] = {"status": "blocked", "summary": "The recordings must exist first.",
                                   "blocked_by": [recordings], "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("start", f"gf-{recordings}", "claude")
    # The recordings' plan is approved now and names the later item in its dependencies text.
    autopilot._set(autopilot.sessions("P", recordings)[0]["id"], "closed", "The request was decided")
    autopilot._move_work("P", recordings, "active", "ready", "The plan is approved")
    # A plan does not add the wait now. The board recorded it before this check, so the test adds the row itself.
    assert autopilot._add_blockers("P", recordings, [later]) == []
    with closing(autopilot._db()) as db, db:
        db.execute("INSERT INTO work_blockers VALUES (?,?,?)", ("P", recordings, later))
    assert autopilot._waiting_items("P") == {recordings}

    autopilot.tick()

    assert autopilot._waiting_items("P") == set()
    assert host.calls[-1] == ("start", f"gf-{recordings}", "claude")
    assert autopilot.sessions("P", later)[0]["reason"] == f"Waits for GF-{recordings}"


def test_a_plan_wait_that_closes_a_loop_through_a_waiting_session_is_not_kept(tmp_path):
    # Live on 2026-12-02: the session of GF-260 waited for GF-258 and GF-259. The plan of GF-258 said "GF-259,
    # GF-260 and GF-261 wait for this item", so the board recorded that GF-258 waits for GF-260. Then GF-259
    # reported that it waits for GF-258. No item could start, and GF-259 went to the owner five times in one day.
    ledger = Ledger(tmp_path / "work.sqlite")
    prototype = ready_item(ledger, "a", "Build the prototype")
    recordings = ready_item(ledger, "b", "Record the practice sessions")
    report = ready_item(ledger, "c", "Write the gate report")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    host.reports[f"gf-{report}"] = {"status": "blocked", "summary": "Both must merge first.",
                                    "blocked_by": [prototype, recordings], "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", report)[0]["reason"] == f"Waits for GF-{prototype}, GF-{recordings}"
    # As GF-258: the item is ready to build, and no session works on it.
    autopilot._set(autopilot.sessions("P", recordings)[0]["id"], "closed", "Planned again")
    autopilot._move_work("P", recordings, "active", "ready", "Planned again")

    # A plan does not add the wait now. The board recorded it before this change, so the test adds the row itself.
    assert autopilot._add_blockers("P", recordings, [report]) == []
    with closing(autopilot._db()) as db, db:
        db.execute("INSERT INTO work_blockers VALUES (?,?,?)", ("P", recordings, report))
    host.reports[f"gf-{prototype}"] = {"status": "blocked", "summary": "The recordings must exist first.",
                                       "blocked_by": [recordings], "request": REQUEST, "at": host.now}
    autopilot.tick()

    waiting = autopilot.sessions("P", prototype)[0]
    assert (waiting["state"], waiting["reason"]) == ("finished", f"Waits for GF-{recordings}")
    assert open_agent_actions(ledger) == []
    assert autopilot._waiting_items("P") == set()
    assert host.calls[-1] == ("start", f"gf-{recordings}", "claude")


def test_a_blocked_report_whose_items_cannot_be_waited_for_goes_back_to_the_agent_once_then_to_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ready_item(ledger, "a", "Use the renamed check")
    second = ready_item(ledger, "b", "Rename the check")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    host.reports[f"gf-{second}"] = {"status": "blocked", "summary": "Wait.", "blocked_by": [first], "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", second)[0]["reason"] == f"Waits for GF-{first}"

    # The first item cannot wait for the second in turn, and nobody can wait for itself or for an unknown item.
    blocked = {"status": "blocked", "summary": "I wait for the other one.", "blocked_by": [second, first, 999],
               "request": REQUEST}
    host.reports[f"gf-{first}"] = {**blocked, "at": host.now}
    autopilot.tick()
    assert host.calls[-1] == ("send", f"gf-{first}", SEND_BACK)
    assert autopilot.sessions("P", first)[0]["state"] == "working" and open_agent_actions(ledger) == []

    host.now += 1
    host.reports[f"gf-{first}"] = {**blocked, "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", first)[0]["state"] == "needs_you"
    assert open_agent_actions(ledger) == [(first, "riley", request_text(REQUEST))]


def test_a_session_at_the_owner_starts_to_wait_when_the_item_that_it_named_can_be_waited_for(tmp_path):
    # Live on 2026-12-01: GF-344 named an item that the factory did not work on, so its report went to the owner with
    # "Nothing is needed from the owner". The factory then took that item, and the action stayed open.
    ledger = Ledger(tmp_path / "work.sqlite")
    build = ready_item(ledger, "a", "Land the installer change")
    limit = ledger.capture("P", "riley", "c-b", "Raise the size limit of the installer")["id"]
    ledger.transition("P", "riley", "t1", limit, 1, "declined", reason="Not now")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    blocked = {"status": "blocked", "summary": "The size limit must go up first.", "blocked_by": [limit],
               "request": REQUEST}
    host.reports[f"gf-{build}"] = {**blocked, "at": host.now}
    autopilot.tick()  # the first ask goes back to the agent
    host.now += 1
    host.reports[f"gf-{build}"] = {**blocked, "at": host.now}
    autopilot.tick()
    assert open_agent_actions(ledger) == [(build, "riley", request_text(REQUEST))]

    ledger.transition("P", "riley", "t2", limit, 2, "needs_triage")
    autopilot.tick()

    waiting = autopilot.sessions("P", build)[0]
    assert (waiting["state"], waiting["reason"]) == ("finished", f"Waits for GF-{limit}")
    assert open_agent_actions(ledger) == []


def test_builds_whose_pull_requests_fail_the_same_check_wait_for_one_item_instead_of_going_back(tmp_path):
    # Live on 2026-11-10: dev's rules required a check that no job reported. Each build was told to fix its own
    # branch, and eight of them became actions for the owner.
    ledger = Ledger(tmp_path / "work.sqlite")
    items = [ready_item(ledger, str(n), f"Change {n}") for n in range(3)]
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 3)
    autopilot.tick()
    for item in items:
        host.reports[f"gf-{item}"] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    for item in items:
        host.reports[f"gf-{item}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert sum(call[0] == "publish" for call in host.calls) == 3

    for item in items[:2]:
        host.prs[f"gf-{item}"].update(checks="FAILURE", failed=["checks ran"])
    autopilot.tick()
    assert host.calls[-1][0] == "resume" and "did not merge: a check failed." in host.calls[-1][2]  # two can be chance

    host.prs[f"gf-{items[2]}"].update(checks="FAILURE", failed=["checks ran", "lint"])
    host.prs[f"gf-{items[1]}"].update(checks="FAILURE", failed=["checks ran"])
    autopilot._set(autopilot.sessions("P", items[0])[0]["id"], "finished", autopilot_module.MERGING)
    autopilot._set(autopilot.sessions("P", items[1])[0]["id"], "finished", autopilot_module.NOT_MERGED)
    resumes = sum(call[0] == "resume" for call in host.calls)
    autopilot.tick()

    shared = next(w for w in ledger.list_work("P") if w["title"].startswith("Shared failure"))
    assert shared["title"] == "Shared failure: the check 'checks ran' fails on several pull requests"
    assert all(f"/pull/{item}" in shared["detail"] for item in items)
    builds = [next(s for s in autopilot.sessions("P", item) if s["purpose"] == "build") for item in items]
    assert [s["reason"] for s in builds] == [f"Waits for GF-{shared['id']}"] * 3
    assert sum(call[0] == "resume" for call in host.calls) == resumes and open_agent_actions(ledger) == []
    assert len([w for w in ledger.list_work("P") if w["title"].startswith("Shared failure")]) == 1


def test_the_plugin_takes_blocked_by_only_with_a_blocked_report(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6").mkdir()

    refused = plugin.report({"session": "gf-6", "status": "progress", "summary": "Wait", "blocked_by": [192]})
    assert refused.startswith("blocked_by goes with status blocked")

    assert plugin.report({"session": "gf-6", "status": "blocked", "summary": "GF-192 must merge first.",
                          "blocked_by": [192]}) == "Reported to the Gemba board."
    assert '"blocked_by": [192]' in (tmp_path / "gf-6" / "report.json").read_text()


def test_the_plugin_takes_wait_until_only_with_a_blocked_report_and_a_utc_time_in_the_next_30_days(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "gf-6").mkdir()
    soon = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(days=2)
    refused = "wait_until goes with status blocked"

    for status, until in [("progress", soon.strftime("%Y-%m-%dT%H:%M:%SZ")),
                          ("blocked", "2020-01-01T00:00:00Z"),  # in the past
                          ("blocked", (soon + timedelta(days=40)).strftime("%Y-%m-%dT%H:%M:%SZ")),
                          ("blocked", soon.strftime("%Y-%m-%dT%H:%M:%S+02:00")),  # not UTC
                          ("blocked", "next Tuesday")]:
        answer = plugin.report({"session": "gf-6", "status": status, "summary": "Wait", "wait_until": until})
        assert answer.startswith(refused), (status, until)

    assert plugin.report({"session": "gf-6", "status": "progress", "summary": "Tests run",
                          "wait_until": ""}) == "Reported to the Gemba board."  # an empty field is no wait

    # No request for the owner: the board wakes the session by itself.
    assert plugin.report({"session": "gf-6", "status": "blocked", "summary": "The comment period ends in two days.",
                          "wait_until": soon.strftime("%Y-%m-%dT%H:%M:%SZ")}) == "Reported to the Gemba board."
    assert json.loads((tmp_path / "gf-6" / "report.json").read_text())["wait_until"] == soon.timestamp()


def test_a_build_waits_for_one_item_when_devs_rules_ask_for_a_check_that_no_job_reports(tmp_path):
    # Live on 2026-11-10: the checks of GF-158 passed, and the queue refused it on each tick, with no end.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Change")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item}"] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[f"gf-{item}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[f"gf-{item}"]["checks"] = "SUCCESS"

    def refuse(name):
        raise HostError('{"message":"Pull request Required status check \\"code health\\" is expected."}')
    host.enqueue = refuse
    older = ready_item(ledger, "b", "Older work")
    autopilot.tick()

    shared = next(w for w in ledger.list_work("P") if w["title"].startswith("Shared failure"))
    assert shared["title"] == "Shared failure: the check 'code health' fails on several pull requests"
    build = next(s for s in autopilot.sessions("P", item) if s["purpose"] == "build")
    assert build["reason"] == f"Waits for GF-{shared['id']}"
    # The owner is told at once: only he can change the rules, and the agent's repair can take long.
    [(_, _, body)] = open_agent_actions(ledger)
    assert body.startswith(f'GF-{item}: the pull requests cannot merge. The rules of dev ask for the check "code health"')
    # The item that the build waits for is planned before the older item is built.
    assert host.calls[-1][:2] == ("start", f"gf-{shared['id']}-plan")
    assert [(purpose, w["id"]) for purpose, w in autopilot.queue("P")] == [("build", older)]



def test_a_build_gets_its_pull_request_back_when_the_queue_refuses_it_for_an_open_review_conversation(tmp_path):
    # Live on 2026-12-01: a code scan note was not resolved, and the board tried to queue GF-256 539 times in 21 hours.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Change")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    build = f"gf-{item}"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[f"{build}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[build]["checks"] = "SUCCESS"
    refusal = "TLS handshake timeout"

    def refuse(name):
        raise HostError(refusal)
    host.enqueue = refuse
    autopilot.tick()
    assert host.calls[-1] == ("publish", build)  # a network error is tried again on the next tick

    refusal = '{"message":"Pull request A conversation must be resolved before this pull request can be merged."}'
    autopilot.tick()

    assert host.calls[-1][:2] == ("resume", build)
    assert "did not merge: a review conversation is not resolved." in host.calls[-1][2]


PROPOSAL = {"question": "Run the lint check once per pull request", "hypothesis": "Fewer reruns",
            "intervention": "Drop the push trigger", "measure": "rework", "case": "Reruns cost time."}


def test_a_decision_from_an_old_page_changes_nothing_and_a_form_sent_two_times_is_one_decision(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item['id']}-plan"] = {"status": "progress", "at": host.now, "summary": "A proposal.", "proposal": PROPOSAL}
    autopilot.tick()
    proposal = next(w for w in ledger.list_work("P") if w["title"].startswith("Improvement: "))
    action = next(a for a in ledger.list_actions("P") if a["work_id"] == proposal["id"])

    with pytest.raises(LedgerConflict, match="closed or changed"):
        autopilot.decide("P", proposal["id"], action["id"], "riley", "d1", proposal["version"], action["version"] + 1, True)
    assert ledger.get_work("P", proposal["id"])["state"] == "discovery"  # the refused decision did not move the item
    assert [w for w, _, _ in open_agent_actions(ledger)] == [proposal["id"]]

    for _ in range(2):  # the browser sends the same form two times
        autopilot.decide("P", proposal["id"], action["id"], "riley", "d2", proposal["version"], action["version"], True)
    assert ledger.get_work("P", proposal["id"])["state"] == "needs_triage"
    assert open_agent_actions(ledger) == []


def test_a_reply_that_comes_after_a_stop_does_not_start_the_stopped_session_again(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    report_two_times(autopilot, host, name, {"status": "question", "summary": "Which runner is slow?", "request": REQUEST})

    autopilot.ask("P", item["id"], "riley", "x1", "stop")
    autopilot.ask("P", item["id"], "riley", "x2", "reply", "runner-2")  # both wait for the same tick
    autopilot.tick()

    session = autopilot.sessions("P", item["id"])[0]
    assert session["state"] == "stopped"
    assert host.calls[-1] == ("close", name)  # the reply was not sent and the session was not started again
    assert autopilot.requests(session["id"])[0]["result"] == "The session had already ended"


def test_a_report_in_a_wrong_form_does_not_stop_the_tick_and_the_quiet_session_is_still_nudged(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Tidy the docs")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    host.reports[name] = ["a list is not a report"]
    autopilot.tick()
    host.reports[name] = {"status": "progress", "summary": "Half done", "at": host.now, "new_items": 5}
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["report"] == "Half done"

    def cut_report(name):
        raise ValueError("Unterminated string")  # a report file that is not complete JSON

    host.result = cut_report
    host.now += QUIET_SECONDS
    autopilot.tick()
    assert host.calls[-1] == ("send", name, NUDGE)
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"


def test_a_report_whose_request_to_the_owner_is_refused_is_read_again_on_the_next_tick(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Export the board")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"
    report = {"status": "done", "summary": "Export as CSV", "request": REQUEST,
              "plan": {**PLAN, "recommendation": "ready", "repository": "P", "acceptance": "A CSV downloads",
                       "product_question": "Should the export include archived items?"}}
    host.reports[name] = {**report, "at": host.now}
    autopilot.tick()  # the first question goes back to the agent
    host.now += 1
    host.reports[name] = {**report, "at": host.now}
    working_open_action = autopilot._open_action

    def refused(project, work_id, body):
        raise LedgerConflict("the ledger refused the write")

    autopilot._open_action = refused
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"  # the report is not marked as read
    assert open_agent_actions(ledger) == []

    autopilot._open_action = working_open_action
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "finished"
    assert [w for w, _, _ in open_agent_actions(ledger)] == [item["id"]]


def test_an_item_that_no_tool_can_start_does_not_hold_the_next_item_and_its_alert_closes_when_it_no_longer_waits(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "First")
    ledger.transition("P", "riley", "r1", first["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    second = ledger.capture("P", "riley", "c2", "Second")
    host = FakeHost()
    build, plan = f"gf-{first['id']}", f"gf-{second['id']}-plan"
    working_start = host.start

    def start_without_the_first_item(name, tool, prompt, repository, branch, model=None, effort=None):
        if name == build:
            raise HostError("the worktree of this item is broken")
        working_start(name, tool, prompt, repository, branch)

    def stop_fails(name):
        raise HostError("the agent container did not answer")

    host.start, host.stop = start_without_the_first_item, stop_fails
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()
    autopilot.tick()
    assert [s["name"] for s in autopilot.sessions("P")] == [plan]
    assert len(open_alerts(autopilot)) == 1  # one alert, also after the second item started

    ledger.transition("P", "riley", "r2", first["id"], ledger.get_work("P", first["id"])["version"], "needs_triage")
    ledger.transition("P", "riley", "r3", first["id"], ledger.get_work("P", first["id"])["version"], "declined", reason="Not now")
    autopilot.tick()
    assert open_alerts(autopilot) == []


def test_an_item_is_never_in_work_without_its_session_on_record(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "First")
    ledger.transition("P", "riley", "r1", item["id"], 1, "ready", owner="riley", acceptance="It works", plan=PLAN)
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    session_rows = []

    def session_rows_at_the_move(project, actor, key, operation, payload, apply):
        def apply_and_look(conn, now):
            result = apply(conn, now)
            if operation != "schedule":  # the roadmap days of the item are not a move
                session_rows.extend(r[0] for r in conn.execute("SELECT name FROM agent_sessions"))
            return result
        return working_command(project, actor, key, operation, payload, apply_and_look)

    working_command, ledger._command = ledger._command, session_rows_at_the_move
    autopilot.tick()

    assert ledger.get_work("P", item["id"])["state"] == "active"
    assert session_rows == [f"gf-{item['id']}"]  # the row is written in the transaction that moves the item


def test_a_busy_database_skips_the_rest_of_the_minute_and_another_database_fault_is_not_hidden(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    ledger.capture("P", "riley", "c1", "First")
    autopilot = Autopilot(ledger, FakeHost())
    autopilot.save_settings("P", "riley", "s1", True, 1)

    def busy(project, host_now):
        raise autopilot_module.sqlite3.OperationalError("database is locked")

    def broken(project, host_now):
        raise autopilot_module.sqlite3.OperationalError("no such table: work")

    autopilot._start_sessions = busy
    autopilot.tick()  # no error: the next minute tries again
    autopilot._start_sessions = broken
    with pytest.raises(autopilot_module.sqlite3.OperationalError, match="no such table"):
        autopilot.tick()


def test_the_plugin_refuses_a_report_for_another_session_and_a_report_that_the_board_cannot_read(tmp_path, monkeypatch):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    (tmp_path / "gf-6").mkdir()
    (tmp_path / "gf-6-review").mkdir()
    monkeypatch.setattr(plugin, "own_session", lambda: "gf-6")

    # The build session sends the verdict of its own review.
    refused = plugin.report({"session": "gf-6-review", "status": "done", "summary": "Good.", "verdict": "approve"})
    assert refused == "You are session gf-6: report with that name. A session reports only for itself."
    assert not (tmp_path / "gf-6-review" / "report.json").exists()

    # Each non-English letter is six bytes in the record, so this report is longer than the board reads.
    long_items = [{"title": "é" * 500, "detail": "é" * 4000} for _ in range(20)]
    refused = plugin.report({"session": "gf-6", "status": "progress", "summary": "Found work.", "new_items": long_items})
    assert refused.startswith("The report is too long for the board.")
    assert not (tmp_path / "gf-6" / "report.json").exists()

    assert plugin.report({"session": "gf-6", "status": "progress", "summary": "Half done."}) == "Reported to the Gemba board."


def test_mark_done_on_a_question_tells_the_agent_that_waits_to_decide_and_carry_on(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    report_two_times(autopilot, host, f"gf-{item}", {"status": "question", "summary": "Keep the old flag?", "request": REQUEST})
    assert autopilot.sessions("P", item)[0]["state"] == "needs_you"
    action = next(a for a in ledger.list_actions("P") if a["kind"] == "agent" and a["state"] == "open")

    autopilot.close("P", item, action["id"], "riley", "k1", action["version"])
    autopilot.tick()

    assert host.calls[-1] == ("send", f"gf-{item}", NO_ANSWER)
    assert autopilot.sessions("P", item)[0]["state"] == "working" and open_agent_actions(ledger) == []


def test_a_publish_that_only_the_build_can_repair_goes_back_to_the_build_and_not_to_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item}", f"gf-{item}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.publish_error = "refused: the pull request title is not type(scope): summary"

    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()

    assert host.calls[-2] == ("publish", build)
    assert host.calls[-1][:2] == ("resume", build) and "it was not published: refused: the pull request title" in host.calls[-1][2]
    assert autopilot.sessions("P", item)[0]["state"] == "working" and open_agent_actions(ledger) == []
    autopilot.tick()
    assert host.calls[-1][:2] == ("resume", build)  # no new try to publish each minute


def test_a_proposal_gets_its_request_when_the_run_died_before_the_request_was_made(tmp_path, monkeypatch):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item}"] = {"status": "progress", "summary": "Half done.", "proposal": PROPOSAL, "at": host.now}

    def die(*args):
        raise RuntimeError("the run died")

    monkeypatch.setattr(autopilot, "_open_action", die)
    with pytest.raises(RuntimeError):
        autopilot.tick()  # the proposal is in Needs a look first, and no request asks the owner
    monkeypatch.undo()
    autopilot.tick()  # the board reads the same report again

    proposal = next(w for w in ledger.list_work("P") if w["title"].startswith("Improvement: "))
    assert proposal["state"] == "discovery"
    assert [work_id for work_id, _, _ in open_agent_actions(ledger)] == [proposal["id"]]


def test_an_approve_does_not_count_when_the_build_changed_during_the_review(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item}", f"gf-{item}-review"
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    assert host.calls[-1][:2] == ("start", review)
    # A reply of the owner that waited for a free place reaches the build now, and the build works again.
    autopilot._set(next(s["id"] for s in autopilot.sessions("P", item) if s["purpose"] == "build"), "working", "")
    host.activity[build] = host.now

    host.reports[review] = {"status": "done", "summary": "Every criterion met", "verdict": "approve", "at": host.now}
    autopilot.tick()

    assert ("publish", build) not in host.calls
    assert {s["purpose"]: (s["state"], s["reason"]) for s in autopilot.sessions("P", item)} == {
        "build": ("working", ""), "review": ("closed", "The build changed during the review")}
    host.now += 1
    host.reports[build] = {"status": "done", "summary": "Built again", "at": host.now}
    autopilot.tick()
    assert host.calls[-1][:2] == ("start", review)  # the new commits get their own review


def test_a_size_request_that_someone_moved_to_new_requests_gets_no_agent(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    ledger.capture("P", "riley", "c1", "Department size: add one agent to Build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)

    autopilot.tick()

    assert host.calls == []


# The next four faults came out of the workload rehearsal (qualification/factory_soak.py, 2026-11-28).

def test_mark_done_at_the_review_limit_gives_the_build_the_last_review_and_the_boards_request(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Fix the flaky test")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    build, review = f"gf-{item}", f"gf-{item}-review"
    for finding in ("Finding 1", "Finding 2", "Finding 3"):
        host.now += 1
        host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
        autopilot.tick()
        host.reports[review] = {"status": "done", "summary": finding, "verdict": "changes", "at": host.now}
        autopilot.tick()
    action = next(a for a in ledger.list_actions("P") if a["kind"] == "agent" and a["state"] == "open")
    assert action["body"] == REVIEW_LIMIT_REQUEST

    autopilot.close("P", item, action["id"], "riley", "k1", action["version"])
    autopilot.tick()

    verb, name, text = host.calls[-1]
    assert (verb, name) == ("resume", build)
    assert "Finding 3" in text and action["body"] in text and "The owner marked it done and wrote no reply" in text
    assert autopilot.sessions("P", item)[0]["state"] == "working" and open_agent_actions(ledger) == []

    # Mark done gives the build three new rounds: the next review that asks for changes goes to the build, not to the owner.
    host.now += 1
    host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    # The fourth review gets the findings of the three reviews before it, and the order to report all faults at once.
    assert "Earlier review 1 asked for these changes:\nFinding 1\n" in host.prompts[review]
    assert "Earlier review 3 asked for these changes:\nFinding 3\n" in host.prompts[review]
    assert "Find all faults in this one review." in host.prompts[review]
    # A later review checks the corrections only, and a small fault becomes a new item, so a large item ends.
    assert "do not review the other code again" in host.prompts[review]
    assert "does not hold the item: report it in new_items" in host.prompts[review]
    host.reports[review] = {"status": "done", "summary": "Finding 4", "verdict": "changes", "at": host.now}
    autopilot.tick()
    assert host.calls[-1][:2] == ("resume", build) and "Finding 4" in host.calls[-1][2]
    assert open_agent_actions(ledger) == []

    # At the next limit the request gives the total, so the owner sees that the build does not get nearer to an approval.
    for finding in ("Finding 5", "Finding 6"):
        host.now += 1
        host.reports[build] = {"status": "done", "summary": "Built", "at": host.now}
        autopilot.tick()
        host.reports[review] = {"status": "done", "summary": finding, "verdict": "changes", "at": host.now}
        autopilot.tick()
    assert open_agent_actions(ledger)[0][2].startswith(
        "Choose what the agent does next: 6 checks of its work asked for changes. You let the agent continue before, "
        "and each later check found more faults. Recommended: press Mark done.")


def test_a_session_that_stayed_on_the_host_after_the_board_ended_it_is_stopped_in_the_next_run(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Refactor the proxy")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    plan = f"gf-{item['id']}-plan"
    autopilot.ask("P", item["id"], "riley", "a1", "stop")
    autopilot.tick()
    assert autopilot.sessions("P", item["id"])[0]["state"] == "stopped"
    host.activity[plan] = host.now  # the stop did not end the session on the host
    host.activity["gf-999"] = host.now  # a session that the board has no record of

    autopilot.tick()

    assert plan not in host.activity and "gf-999" in host.activity


def test_the_owner_gets_one_request_each_day_for_a_check_that_no_job_reports_when_no_item_is_left_to_wait_for(tmp_path):
    # The state of Demo on 2026-11-27: dev asks for "code health", and the pull requests report "code health (size)".
    ledger = Ledger(tmp_path / "work.sqlite")
    # The item about this check closed today with no repair, so a build cannot wait for it.
    shared = ledger.capture("P", "riley", "c-s", "Shared failure: the check 'code health' fails on several pull requests")
    ledger.transition("P", "riley", "t-s", shared["id"], 1, "declined", reason="Only the owner can change the rules of dev")
    item = ready_item(ledger, "a", "Change")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item}"] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[f"gf-{item}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[f"gf-{item}"]["checks"] = "SUCCESS"

    def refuse(name):
        raise HostError('{"message":"Pull request Required status check \\"code health\\" is expected."}')
    host.enqueue = refuse
    autopilot.tick()

    action = next(a for a in ledger.list_actions("P") if a["kind"] == "agent" and a["state"] == "open")
    assert action["body"].startswith(f'GF-{item}: the pull requests cannot merge. The rules of dev ask for the check "code health"')
    # "Mark done" does not bring the request back on the same day. The board still tries the pull request each minute.
    autopilot.close("P", item, action["id"], "riley", "k1", action["version"])
    autopilot.tick()
    assert open_agent_actions(ledger) == []
    build = next(s for s in autopilot.sessions("P", item) if s["purpose"] == "build")
    assert (build["state"], build["reason"]) == ("finished", "Published: waits for its checks")


def test_the_owner_gets_one_request_when_the_repository_has_no_check(tmp_path, monkeypatch):
    # The test repository on 2026-11-28: three approved pull requests waited for checks that did not exist, with no word.
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Change")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item}"] = {"status": "done", "summary": "Built", "at": host.now}
    autopilot.tick()
    host.reports[f"gf-{item}-review"] = {"status": "done", "summary": "Met", "verdict": "approve", "at": host.now}
    autopilot.tick()
    host.prs[f"gf-{item}"]["checks"] = None  # GitHub has no check for this pull request

    autopilot.tick()
    assert open_agent_actions(ledger) == []  # a repository with checks is in this state for some seconds

    # GF-541, 2026-12-02: GitHub started no check for one pull request. So the board first closes the pull request
    # and opens it again, which starts the checks. The owner gets the request only when that did not help.
    settings.set_values(ledger, "P", "riley", "no-wait", {"no_check_minutes": 0})
    autopilot.tick()
    assert host.calls[-1] == ("restart-checks", f"gf-{item}")
    assert open_agent_actions(ledger) == []

    autopilot.tick()
    autopilot.tick()
    assert host.calls.count(("restart-checks", f"gf-{item}")) == 1
    [(_, _, body)] = open_agent_actions(ledger)  # one request, not one each minute
    assert body.startswith(f"GF-{item}: the pull requests cannot merge.") and "report no check" in body
    assert ("enqueue", f"gf-{item}") not in host.calls


def test_a_wait_ends_when_the_owner_stops_the_item_that_the_session_waits_for(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    blocked = ready_item(ledger, "a", "Use the renamed check")
    blocker = ready_item(ledger, "b", "Rename the check")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{blocked}"] = {"status": "blocked", "summary": "The rename must merge first.",
                                     "blocked_by": [blocker], "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", blocked)[0]["reason"] == f"Waits for GF-{blocker}"
    assert host.calls[-1] == ("start", f"gf-{blocker}", "claude")

    # The stopped item is a new request again, and no agent starts on it: the wait would have no end.
    autopilot.ask("P", blocker, "riley", "a1", "stop")
    autopilot.tick()

    assert host.calls[-1][:2] == ("send", f"gf-{blocked}") and f"GF-{blocker} is needs triage" in host.calls[-1][2]
    assert autopilot.sessions("P", blocked)[0]["state"] == "working"


def test_an_improvement_that_made_lead_time_worse_gets_one_undo_item_and_an_alert_until_that_item_is_closed(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    autopilot = Autopilot(ledger, FakeHost())
    proposal = ledger.capture("P", "agent", "c0", "Improvement: Shorter plans", detail="Measure: lead_time")
    # 20 items before the improvement take 1 or 2 days from ready to done. The improvement is delivered on Nov 21,
    # and the 20 items after it take 30 days each.
    lead_times = [(datetime(2026, 10, 1, tzinfo=timezone.utc) + timedelta(days=i), [1, 2][i % 2]) for i in range(20)]
    lead_times += [(datetime(2026, 11, 21, 1, tzinfo=timezone.utc) + timedelta(days=i), 30) for i in range(20)]
    items = [ledger.capture("P", "riley", f"c{i + 1}", f"Item {i + 1}")["id"] for i in range(len(lead_times))]
    with closing(ledger._connect()) as db, db:
        db.execute("INSERT INTO events(project,work_id,actor,command,payload,created_at) "
                   "VALUES ('P',?,'autopilot','transition','{\"state\": \"done\"}','2026-11-21T00:00:00+00:00')", (proposal["id"],))
        for item, (ready, days) in zip(items, lead_times):
            for state, at in (("ready", ready), ("done", ready + timedelta(days=days))):
                db.execute("INSERT INTO events(project,work_id,actor,command,payload,created_at) VALUES ('P',?,'autopilot','transition',?,?)",
                           (item, json.dumps({"state": state}), at.isoformat()))

    autopilot._undo_worse_improvements("P")
    autopilot._undo_worse_improvements("P")

    undo = [w for w in ledger.list_work("P") if w["title"] == "Undo: Shorter plans"]
    assert len(undo) == 1
    assert open_alerts(autopilot) == [f"P: the improvement GF-{proposal['id']} made the factory worse. GF-{undo[0]['id']} undoes its change."]

    ledger.transition("P", "riley", "t1", undo[0]["id"], undo[0]["version"], "declined", reason="Keep the change")
    autopilot._undo_worse_improvements("P")

    assert open_alerts(autopilot) == [] and len(autopilot.alerts()) == 1
    assert len([w for w in ledger.list_work("P") if w["title"].startswith("Undo: ")]) == 1


def test_the_host_sets_only_the_sonar_secret_and_reads_its_value_from_stdin(tmp_path):
    script = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba-session"
    (tmp_path / ".profile").write_text("")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "gh").write_text(f'#!/bin/sh\necho "$@" > {tmp_path}/gh-arguments\ncat > {tmp_path}/gh-stdin\n')
    (bin_dir / "gh").chmod(0o755)

    def run(command):
        env = {"HOME": str(tmp_path), "PATH": f"{bin_dir}:/usr/bin:/bin", "SSH_ORIGINAL_COMMAND": command}
        return subprocess.run(["bash", str(script)], env=env, input="the-key", capture_output=True, text=True)

    refused = run("set-secret owner/repository DEPLOY_KEY")
    assert (refused.returncode, refused.stderr.strip()) == (2, "the board can set only SONAR_TOKEN")
    assert not (tmp_path / "gh-arguments").exists()

    assert run("set-secret owner/repository SONAR_TOKEN").returncode == 0
    assert (tmp_path / "gh-arguments").read_text() == "secret set SONAR_TOKEN --repo owner/repository\n"
    assert (tmp_path / "gh-stdin").read_text() == "the-key"


def test_the_factory_qa_lead_runs_all_the_time_and_hears_of_each_new_condition_once(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)

    autopilot.tick()
    assert host.calls == [("start", "factory-qa", "claude")]
    assert host.targets["factory-qa"] == ("itigges22/gemba-board", "main")
    assert host.prompts["factory-qa"] == factory_qa.NO_NEWS

    # A new factory alert goes to the lead one time. The lead hears of it again only after 6 hours.
    autopilot._open_alert("disk/server", "The disk of the dev server is full.")
    host.now += 60
    autopilot.tick()
    assert host.calls[-1][:2] == ("send", "factory-qa") and "The disk of the dev server is full." in host.calls[-1][2]
    calls = len(host.calls)
    host.now += 60
    autopilot.tick()
    assert host.calls[calls:] == []
    host.now += factory_qa.REMIND_SECONDS
    autopilot.tick()
    assert "The disk of the dev server is full." in host.calls[-1][2]

    # A lead that ended starts again with the open conditions, but not more often than each 5 minutes.
    del host.activity["factory-qa"]
    host.now += 60
    autopilot.tick()
    assert host.calls[-1] == ("start", "factory-qa", "claude")
    assert "The disk of the dev server is full." in host.prompts["factory-qa"]

    # A lead that cannot start gives the owner one alert, which closes when the lead runs again.
    del host.activity["factory-qa"]
    host.start = lambda *args, **kwargs: (_ for _ in ()).throw(HostError("the disk is full"))
    host.now += factory_qa.RESTART_SECONDS
    autopilot.tick()
    assert any("The factory QA lead could not start" in text for text in open_alerts(autopilot))
    del host.start
    host.now += factory_qa.RESTART_SECONDS
    autopilot.tick()
    assert not any("The factory QA lead" in text for text in open_alerts(autopilot))


def test_an_agents_request_goes_to_the_qa_lead_first_and_its_reply_reaches_the_agent_without_the_owner(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    name = f"gf-{item['id']}-plan"

    report_two_times(autopilot, host, name, {"status": "question", "summary": "Which runner?", "request": REQUEST})
    assert autopilot.sessions("P", item["id"])[0]["state"] == "needs_you"
    assert open_agent_actions(ledger) == []  # the owner does not see it
    assert host.calls[-1][:2] == ("send", "factory-qa") and "Request 1:" in host.calls[-1][2]
    assert REQUEST["decision"] in host.calls[-1][2]

    host.now += 60
    host.lead_reports.append({"status": "progress", "summary": "Answered.", "at": host.now,
                              "answers": [{"request": 1, "reply": "Use the second machine."}]})
    autopilot.tick()
    autopilot.tick()  # the next tick delivers the reply, as it does for the owner's reply
    assert ("send", name, "Use the second machine.") in host.calls
    assert autopilot.sessions("P", item["id"])[0]["state"] == "working"
    assert open_agent_actions(ledger) == []

    # A new request replaces the open one, so a late answer to the old request reaches nobody.
    host.now += 60
    host.reports[name] = {"status": "question", "summary": "Which disk?", "request": REQUEST, "at": host.now}
    autopilot.tick()
    host.now += 60
    host.reports[name] = {"status": "question", "summary": "Which runner now?", "request": REQUEST, "at": host.now}
    autopilot.tick()
    assert "Request 3:" in host.calls[-1][2]
    host.now += 60
    host.lead_reports.append({"status": "progress", "summary": "Late.", "at": host.now,
                              "answers": [{"request": 2, "reply": "Too late."}]})
    autopilot.tick()
    autopilot.tick()
    assert ("send", name, "Too late.") not in host.calls and autopilot.sessions("P", item["id"])[0]["state"] == "needs_you"


def test_a_request_goes_to_owner_when_the_qa_lead_says_so_or_does_not_answer_in_two_hours(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ledger.capture("P", "riley", "c1", "Investigate the slow build")
    second = ledger.capture("P", "riley", "c2", "Investigate the slow tests")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    question = {"status": "question", "summary": "Which runner?", "request": REQUEST}
    report_two_times(autopilot, host, f"gf-{first['id']}-plan", question)
    report_two_times(autopilot, host, f"gf-{second['id']}-plan", question)
    assert open_agent_actions(ledger) == []

    host.now += 60
    host.lead_reports.append({"status": "progress", "summary": "One for the owner.", "at": host.now,
                              "answers": [{"request": 1, "to_owner": True}]})
    autopilot.tick()
    assert open_agent_actions(ledger) == [(first["id"], "riley", request_text(REQUEST))]

    host.now += factory_qa.FORWARD_SECONDS
    autopilot.tick()
    assert sorted(open_agent_actions(ledger)) == [(first["id"], "riley", request_text(REQUEST)),
                                                  (second["id"], "riley", request_text(REQUEST))]


def test_the_qa_leads_daily_summary_shows_on_the_flow_page_and_its_note_is_one_alert(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    host.now = datetime(2026, 12, 5, 12, 30, tzinfo=timezone.utc).timestamp()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.tick()
    assert factory_qa.SUMMARY in host.prompts["factory-qa"]  # after 12:00 UTC, once each day
    host.now += 60
    autopilot.tick()
    assert not any(factory_qa.SUMMARY in call[-1] for call in host.calls if call[0] == "send")
    assert autopilot.qa_summary() is None

    host.lead_reports.append({"status": "progress", "summary": "Summary.", "at": host.now,
                              "daily_summary": "Two items delivered. Nothing for you today. The Factory QA Agent",
                              "owner_note": "Pull request 140 changes one of your rules. It waits for your merge."})
    host.now += 60
    autopilot.tick()
    assert dict(autopilot.qa_summary()) == {"day": "2026-12-05", "at": host.now - 60,
                                            "text": "Two items delivered. Nothing for you today. The Factory QA Agent"}
    assert open_alerts(autopilot) == ["From the factory QA lead: Pull request 140 changes one of your rules. It waits "
                                      "for your merge."]

    host.lead_reports.append({"status": "progress", "summary": "Merged.", "at": host.now, "owner_note": ""})
    host.now += 60
    autopilot.tick()
    assert open_alerts(autopilot) == []


def test_the_qa_leads_new_items_become_board_items_that_the_factory_plans(tmp_path):
    # The lead finds work outside the item that it repairs, for example a test that a review asked for, and reports it
    # with new_items. Without this, the work leaves no item and the factory stands idle.
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()

    host.now += 60
    host.lead_reports.append({"status": "progress", "summary": "Found work.", "at": host.now,
                              "new_items": [{"title": "Cover the quick-add parser", "detail": "It has no tests."},
                                            {"title": "Cover the export", "project": " "}]})
    autopilot.tick()
    with closing(autopilot._db()) as db, db:  # a later step failed, so the board reads the same report again
        db.execute("UPDATE qa_lead SET report_at=0")
    autopilot.tick()
    assert len(ledger.list_work("P")) == 2  # the report read twice adds no second copy of an item
    items = {w["title"]: w for w in ledger.list_work("P")}
    assert [(items[title]["state"], items[title]["owner"], items[title]["creator"], items[title]["detail"])
            for title in ("Cover the quick-add parser", "Cover the export")] == [
        ("needs_triage", "riley", "factory-qa", "It has no tests."),
        ("needs_triage", "riley", "factory-qa", "")]
    host.now += 60
    autopilot.tick()  # the next tick gives the new items to plan sessions
    assert sorted(s["work_id"] for s in autopilot.sessions("P") if s["purpose"] == "plan") == sorted(
        item["id"] for item in items.values())


def test_the_qa_lead_names_the_project_of_a_new_item_when_the_board_has_more_than_one(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.save_settings("Q", "riley", "s2", True, 2)
    autopilot.tick()

    host.now += 60
    host.lead_reports.append({"status": "progress", "summary": "Found work.", "at": host.now,
                              "new_items": [{"title": "Cover the parser", "project": "Q"}]})
    autopilot.tick()
    assert [w["title"] for w in ledger.list_work("Q")] == ["Cover the parser"]
    assert ledger.list_work("P") == []


def test_the_plugin_takes_the_qa_leads_fields_only_from_the_qa_lead(tmp_path):
    path = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host" / "gemba_plugin.py"
    spec = importlib.util.spec_from_file_location("gemba_plugin", path)
    plugin = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(plugin)
    plugin.SESSIONS = tmp_path
    plugin.own_session = lambda: None  # as in CI: no factory tmux session runs this test
    (tmp_path / "factory-qa").mkdir()
    (tmp_path / "gf-6").mkdir()

    assert plugin.report({"session": "factory-qa", "status": "progress", "summary": "Answered.",
                          "answers": [{"request": 3, "reply": "Yes."}, {"request": 4, "to_owner": True}],
                          "daily_summary": "All flows."}) == "Reported to the Gemba board."
    logged = json.loads((tmp_path / "factory-qa" / "reports.jsonl").read_text().splitlines()[-1])
    assert logged["answers"] == [{"request": 3, "reply": "Yes."}, {"request": 4, "to_owner": True}]
    assert logged["daily_summary"] == "All flows."

    proposal = {f: "Text." for f in ("question", "hypothesis", "intervention", "case")}
    plugin.report({"session": "factory-qa", "status": "progress", "summary": "Proposed.",
                   "proposal": {**proposal, "measure": "lead_time", "project": "Demo"}})
    logged = json.loads((tmp_path / "factory-qa" / "reports.jsonl").read_text().splitlines()[-1])
    assert logged["proposal"] == {**proposal, "measure": "lead_time", "project": "Demo"}

    plugin.report({"session": "factory-qa", "status": "progress", "summary": "Found work.",
                   "new_items": [{"title": "Cover the parser", "project": "Demo"}]})
    logged = json.loads((tmp_path / "factory-qa" / "reports.jsonl").read_text().splitlines()[-1])
    assert logged["new_items"] == [{"title": "Cover the parser", "detail": "", "project": "Demo"}]

    assert plugin.report({"session": "factory-qa", "status": "progress", "summary": "x",
                          "answers": [{"request": 3}]}).startswith("answers is a list")
    assert plugin.report({"session": "gf-6", "status": "progress", "summary": "x",
                          "daily_summary": "All flows."}).startswith("Only the factory QA lead sends")
    with pytest.raises(LedgerConflict):
        autopilot_module._refuse_agent("factory-qa")


def test_the_qa_lead_hears_when_fewer_than_half_the_daily_goal_were_delivered(tmp_path):
    # 20 to 30 items each day is possible. The lead must work to the goal and tell him why the flow
    # is slow.
    ledger = Ledger(tmp_path / "work.sqlite")
    autopilot = Autopilot(ledger, FakeHost(), qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    items = [ready_item(ledger, str(n), f"Item {n}") for n in range(10)]
    for item in items[:9]:
        autopilot._move_work("P", item, "ready", "done", "Merged")
    now = time.time()  # the board records each delivery at the real time

    slow = [text for key, text in factory_qa._conditions(autopilot, now) if key.startswith("slow/P/")]
    assert len(slow) == 1
    assert slow[0].startswith("P: items delivered in the last 24 hours: 9. The goal is 20 each day.")
    assert factory_qa._delivery_lines(autopilot, now) == [
        "P: items delivered in each of the last 7 days, the oldest first: 0, 0, 0, 0, 0, 0, 9. The goal is 20 each day."]

    autopilot._move_work("P", items[9], "ready", "done", "Merged")  # 10 is half the goal
    assert not any(key.startswith("slow/") for key, _ in factory_qa._conditions(autopilot, time.time()))


def test_the_qa_lead_proposes_an_improvement_that_the_owner_approves_or_declines(tmp_path):
    # The lead may recommend a change that speeds up the flow, for example rented graphics cards,
    # with the reasons and the cost.
    ledger = Ledger(tmp_path / "work.sqlite")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    proposal = {"question": "Rent a second graphics card for the test runs?",
                "hypothesis": "Items wait about 6 hours in the queue for the one card.",
                "intervention": "Rent one card for test runs only, for one week.",
                "case": "Delivery falls from 34 to 1 item a day when the card is busy. The rent is about 60 USD.",
                "measure": "lead_time"}
    report = {"status": "progress", "summary": "Proposed a second card.", "at": host.now, "proposal": proposal}
    host.lead_reports.append(report)
    host.now += 60
    autopilot.tick()
    host.lead_reports.append(dict(report))  # the board reads the whole log again each minute
    host.now += 60
    autopilot.tick()

    [(work_id, _, body)] = open_agent_actions(ledger)
    assert ledger.get_work("P", work_id)["title"] == "Improvement: Rent a second graphics card for the test runs?"
    assert body.startswith("Decide whether the factory changes how it works: Rent a second graphics card")
    assert "The rent is about 60 USD." in body


def test_the_alerts_page_shows_whether_the_qa_lead_works_on_each_alert_and_what_it_does(tmp_path):
    # "I need something so I know what the Factory QA is doing at all times".
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    host = FakeHost()
    autopilot = Autopilot(app.state.ledger, host, qa_lead=True)
    autopilot._open_alert("disk/server", "The disk of the dev server is full.")
    autopilot.tick()
    assert "Factory alert 1, open since" in host.prompts["factory-qa"]  # the lead needs the number for alert_work

    autopilot._open_alert("update/opencode", "Opencode needs an update by hand.")
    host.lead_reports.append({"status": "progress", "summary": "I free the disk of the dev server.", "at": host.now,
                              "alert_work": [{"alert": 1, "doing": "I remove old Docker images."}],
                              "owner_note": "Pull request 150 waits for your merge.",
                              "waits": [{"item": 9, "wait": "GF-8, which merges the parser", "action": "The wait is real."}]})
    host.now += 60
    autopilot.tick()  # reads the report, then tells the lead of the second alert
    autopilot._open_alert("update/codex", "Codex needs an update by hand.")  # the lead hears of it next minute

    client = TestClient(app, base_url=origin)
    client.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": origin})
    page = client.get("/api/alerts").json()
    assert page["qa_now"]["state"] == "Working now"  # its screen changed 60 seconds ago
    assert page["qa_now"]["report"].startswith("I free the disk of the dev server. (")
    lead = {alert["text"]: (alert["qa_state"], alert["qa_doing"]) for alert in page["alerts"]}
    assert lead["The disk of the dev server is full."][0] == "Picked up"
    assert lead["The disk of the dev server is full."][1].startswith("I remove old Docker images. (")
    assert lead["Opencode needs an update by hand."] == ("Told, no answer yet", None)
    assert lead["Codex needs an update by hand."] == ("Not told yet", None)
    assert lead["From the factory QA lead: Pull request 150 waits for your merge."] == (None, None)
    [wait] = page["waits"]
    assert (wait["work_id"], wait["wait"], wait["action"]) == (9, "GF-8, which merges the parser", "The wait is real.")

    # The report stays, but a screen with no change for 10 minutes shows that the lead waits for a message.
    host.now += 600
    autopilot.tick()
    assert client.get("/api/alerts").json()["qa_now"]["state"] == "Waiting for a message"
    del host.activity["factory-qa"]  # the lead's session ended; this tick starts it again
    host.now += 60
    autopilot.tick()
    assert client.get("/api/alerts").json()["qa_now"]["state"] == "Not running"


def test_python_m_runs_the_package_copy_of_the_autopilot(monkeypatch):
    # The service runs python -m gemba.agents.autopilot. factory_qa catches the HostError of gemba.agents.autopilot, so
    # the run must use that copy, not a second __main__ copy with its own classes (the outage of 2026-12-04).
    calls = []
    monkeypatch.setattr(autopilot_module, "main", lambda: calls.append("package copy"))
    with pytest.warns(RuntimeWarning, match="found in sys.modules"):
        runpy.run_module("gemba.agents.autopilot", run_name="__main__")
    assert calls == ["package copy"]


def test_the_qa_lead_owns_the_waits_of_a_blocked_factory_and_ends_a_wait_that_the_work_does_not_need(tmp_path):
    # 2026-12-05: each item waited (for a date, another item or the graphics card), no agent worked, and nothing told
    # the lead. "Do not let a wait leave the factory idle."
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ready_item(ledger, "a", "Read the comments when the comment period ends")
    second = ready_item(ledger, "b", "Add the release notes")
    gated = ledger.capture("P", "riley", "c-c", "Phase 2", detail=f"Waits for board items: GF-{first}.")["id"]
    host = FakeHost()
    host.now = datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc).timestamp()  # before the daily summary hour
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot._add_blockers("P", second, [first])
    autopilot.tick()
    assert [s["work_id"] for s in autopilot.sessions("P")] == [first]

    # The only session waits for a date. Its place is free, and the other items wait: the factory is blocked.
    host.reports[f"gf-{first}"] = {"status": "blocked", "summary": "The comment period ends in two days.",
                                   "wait_until": host.now + 2 * 86400, "at": host.now}
    autopilot.tick()
    message = host.calls[-1]
    assert message[:2] == ("send", "factory-qa")
    assert "P: 1 free places for agents, and no item that the board may start." in message[2]
    assert (f"GF-{first} Read the comments when the comment period ends: session gf-{first}: Waits until 2026-12-07"
            in message[2])
    assert f"GF-{second} Add the release notes: waits for GF-{first} (active)" in message[2]
    assert f"1 items wait only for a plan gate, which stays: GF-{gated}" in message[2]
    calls = len(host.calls)
    host.now += 60
    autopilot.tick()
    assert not any("no item that the board may start" in call[-1] for call in host.calls[calls:])  # told one time

    # The lead ends the wait of the second item, because the notes do not need the comments. The plan gate stays.
    host.lead_reports = [{"status": "progress", "summary": "I check the waits.", "at": host.now, "waits": [
        {"item": second, "wait": f"GF-{first}", "action": "The notes do not need the comments.", "end": True},
        {"item": gated, "wait": "the plan gate", "action": "Phase 2 waits for its gate.", "end": True}]}]
    host.now += 60
    autopilot.tick()  # the lead's step comes last in a minute, so the board starts the item in the next minute
    host.now += 60
    autopilot.tick()
    assert [s["work_id"] for s in autopilot.sessions("P") if s["state"] == "working"] == [second]
    assert [(w["work_id"], w["action"]) for w in autopilot.qa_waits()] == [
        (second, f"The notes do not need the comments. Board: GF-{second}: no longer waits for GF-{first}"),
        (gated, f"Phase 2 waits for its gate. Board: GF-{gated} waits for a plan gate. Only the gate's items end "
                "that wait, so it stays.")]

    # With the autopilot off, a quiet factory is no condition.
    autopilot.save_settings("P", "riley", "s2", False, 1)
    assert not any(key.startswith("blocked/") for key, _ in factory_qa._conditions(autopilot, host.now))


def test_a_factory_with_no_item_that_waits_is_not_blocked(tmp_path, monkeypatch):
    # 2026-12-08: one agent built the last item and one place was free. The board told the lead of a blocked
    # factory with an empty list of waits, but the factory had no more work.
    ledger = Ledger(tmp_path / "work.sqlite")
    last = ready_item(ledger, "a", "Add the parser")
    host = FakeHost()
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()
    assert [(s["work_id"], s["state"]) for s in autopilot.sessions("P")] == [(last, "working")]
    assert autopilot._free("P") == 1 and not autopilot.queue("P")
    assert not any(key.startswith("blocked/") for key, _ in factory_qa._conditions(autopilot, host.now))

    # The review works on the item, then the board waits for its checks and for the merge queue. Each of these
    # steps is the board's own, so the lead has no wait to check.
    host.reports[f"gf-{last}"] = {"status": "done", "summary": "Commit abc", "at": host.now}
    autopilot.tick()
    assert [s["purpose"] for s in autopilot.sessions("P") if s["state"] == "working"] == ["review"]
    assert not any(key.startswith("blocked/") for key, _ in factory_qa._conditions(autopilot, host.now))
    host.reports[f"gf-{last}-review"] = {"status": "done", "summary": "Correct", "verdict": "approve", "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P")[0]["reason"] == autopilot_module.MERGING
    assert not any(key.startswith("blocked/") for key, _ in factory_qa._conditions(autopilot, host.now))
    host.prs[f"gf-{last}"]["checks"] = "SUCCESS"
    autopilot.tick()
    assert autopilot.sessions("P")[0]["reason"] == autopilot_module.QUEUED
    assert not any(key.startswith("blocked/") for key, _ in factory_qa._conditions(autopilot, host.now))

    # A merge queue that does not move for an hour may never move: the lead must see it.
    an_hour_later = time.time() + factory_qa.BOARD_STEP_SECONDS + 60
    monkeypatch.setattr(factory_qa.time, "time", lambda: an_hour_later)
    conditions = dict(factory_qa._conditions(autopilot, host.now))
    assert f"GF-{last} Add the parser: session gf-{last}: In the merge queue" in conditions["blocked/P"]
    monkeypatch.undo()

    # An open item that no session works on and that the board does not start is a wait that the lead must see.
    autopilot._set(autopilot.sessions("P")[0]["id"], "closed", "Stopped")
    conditions = dict(factory_qa._conditions(autopilot, host.now))
    assert (f"GF-{last} Add the parser: no session works on it, and the board does not start it"
            in conditions["blocked/P"])


def test_the_qa_lead_wakes_a_session_that_waits_for_an_item_that_its_work_does_not_need(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    first = ready_item(ledger, "a", "Add the parser")
    second = ready_item(ledger, "b", "Add the release notes")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    session = autopilot.sessions("P")[0]
    autopilot._set(session["id"], "finished", f"Waits for GF-{second}", waits=[second])

    done = autopilot.end_wait("P", session["work_id"], "The parser does not need the notes.", {}, host.now)

    assert done == f"GF-{session['work_id']}: woke {session['name']}"
    assert autopilot.sessions("P", session["work_id"])[0]["state"] == "working"
    assert "the factory QA lead ended this wait: The parser does not need the notes." in host.calls[-1][-1]


def test_the_qa_lead_ends_a_wait_for_a_time_that_no_outside_person_needs(tmp_path):
    # "Make the timing less - unless we are relying on an outside contributor".
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ready_item(ledger, "a", "Add the parser")
    host = FakeHost()
    autopilot = Autopilot(ledger, host)
    autopilot.save_settings("P", "riley", "s1", True, 1)
    autopilot.tick()
    host.reports[f"gf-{item}"] = {"status": "blocked", "summary": "I wait for my test.",
                                  "wait_until": host.now + 2 * 86400, "at": host.now}
    autopilot.tick()
    assert autopilot.sessions("P", item)[0]["reason"].startswith("Waits until ")

    done = autopilot.end_wait("P", item, "The test ended an hour ago.", {}, host.now)

    assert done == f"GF-{item}: woke gf-{item}"
    assert autopilot.sessions("P", item)[0]["state"] == "working"
    assert "the factory QA lead ended your wait for a time: The test ended an hour ago." in host.calls[-1][-1]


def test_the_host_script_uses_the_forge_file_that_the_variable_names(tmp_path):
    # A copy of the host files with one more forge file. Its stand-in function answers for the repository host.
    host = tmp_path / "agent_host"
    shutil.copytree(Path(__file__).resolve().parents[3] / "gemba/agents/agent_host", host)
    (host / "forges" / "other.sh").write_text("""forge_open_prs() { echo '[{"number": 7, "repository": "'"$1"'"}]'; }\n""")

    def run(forge):
        env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "GEMBA_FORGE": forge,
               "SSH_ORIGINAL_COMMAND": "open-prs example/project"}
        return subprocess.run(["bash", str(host / "gemba-session")], env=env, capture_output=True, text=True)

    assert json.loads(run("other").stdout) == {"open": [{"number": 7, "repository": "example/project"}], "published": []}
    refused = run("absent")
    assert (refused.returncode, refused.stderr) == (2, "bad forge\n")


def test_the_host_script_takes_the_address_of_a_repository_from_the_forge_file():
    # The script had the address of GitHub for each clone, so a board with another forge could not fetch.
    host = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host"
    printed = subprocess.run(["bash", "-c", '. "$0"; forge_clone_url example/project', str(host / "forges/github.sh")],
                             capture_output=True, text=True)

    assert printed.stdout == "https://github.com/example/project.git\n"
    assert "github.com" not in (host / "gemba-session").read_text()


def test_a_machine_with_only_opencode_does_each_kind_of_work_with_opencode(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    missing = dict(installed=False, version="", signed_in=None)
    host.tools_report = {"claude": missing, "codex": missing, "agy": missing,
                         "opencode": dict(installed=True, version="2.4", signed_in=True)}
    autopilot = Autopilot(ledger, host, qa_lead=True)
    autopilot.tick()  # with the autopilot off, the board reads the tools
    autopilot.save_settings("P", "riley", "s1", True, 2)

    autopilot.tick()

    # The usual model of OpenCode does only small builds when another tool can plan. Here no other tool is usable.
    assert ("start", f"gf-{item['id']}-plan", "opencode") in host.calls
    assert ("start", "factory-qa", "opencode") in host.calls
    assert open_alerts(autopilot) == []


def test_the_owners_own_choice_of_a_model_comes_before_the_choice_of_the_board(tmp_path):
    ledger = Ledger(tmp_path / "work.sqlite")
    item = ledger.capture("P", "riley", "c1", "Fix the flaky test")
    host = FakeHost()
    host.tools_report = {
        "claude": dict(installed=True, version="2.1", signed_in=True, models=[["opus", "high"]]),
        "codex": dict(installed=True, version="0.172", signed_in=True, models=[["sun-9.1", "max"], ["sun-9.1", "low"]])}
    autopilot = Autopilot(ledger, host)
    autopilot.tick()  # with the autopilot off, the board reads the tools and their models
    board_chooses = {kind: "" for kind in model_choice.KINDS}
    with pytest.raises(ValueError):
        autopilot.save_own_models("P", "riley", "m0", {**board_chooses, "plan": "codex no-such-model max"})

    autopilot.save_own_models("P", "riley", "m1", {**board_chooses, "plan": "codex sun-9.1 low"})
    autopilot.save_settings("P", "riley", "s1", True, 2)
    autopilot.tick()

    # Without the choice, Claude Code is the first tool and plans the item.
    assert ("start", f"gf-{item['id']}-plan", "codex") in host.calls
    assert host.models[f"gf-{item['id']}-plan"] == ("sun-9.1", "low")
    # An empty choice gives the kind of work back to the board.
    autopilot.save_own_models("P", "riley", "m2", board_chooses)
    assert autopilot.models()["own"] == {}
