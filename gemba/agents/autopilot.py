"""Autopilot: the board keeps a few full Claude Code, Codex, Antigravity (agy) and OpenCode sessions working through
its items on their own.

The scheduled job of gemba serve (jobs.py) runs tick() every minute. While autopilot is on for a project, each request passes
through three sessions:
- plan: an item waiting in New requests gets a plan session that investigates read-only and reports a plan. When the
  plan raises no product question, the autopilot applies its recommendation itself: Ready, deferred to a date,
  declined, or a duplicate of the item it names (the owner's standing instructions; the owner can send any of them
  back to triage). Work for another repository moves to the board project of that repository, or the owner gets an
  action to add one. Otherwise the owner decides in triage as usual. No item is set aside without a next step: a deferred item comes back to New requests on its date, and an item that comes back is
  planned again;
- build: a Ready item gets a build session that does the work, runs the tests and commits on its own branch,
  gf-<id>, in the agent container. Published, the branch takes a contributor's name from the pull request's
  conventional title, such as fix/retry-loop, so no agent/ branch is on the public repository;
- review: a finished build gets a review session with another tool, which checks the branch against the
  acceptance criteria and runs the tests. Approved, the branch is pushed and opened as a pull request against the work branch,
  and the item is Done. Changes requested, the build session gets the findings and carries on; after three such
  rounds the owner decides.
A session that goes quiet for five minutes is nudged once, one that ends without reporting done is restarted once,
and a plan reported without the board's plan fields is asked for them once. The owner gets an action on My actions,
which the notices timer pings, only when a session asks a product question or is blocked, a plan needs the owner's
decision, three reviews asked for changes, or an approved branch could not be published. A session that the nudge or
the restart did not help is no action: the autopilot starts it again each 30 minutes. Each action is one short line in Simplified Technical English; the item page has the
full report. The owner's reply, stop or accept from the item page ends that action at once and is delivered by a later
tick; a failed delivery opens a new action.
Work is taken in the roadmap's order (roadmap.plan_order: by start day, then the undated, by ID), so the roadmap
shows the queue. At most max_sessions sessions work at once. A session that has finished, or waits for the owner's answer to its
question or blocker, frees its slot, so other work goes on meanwhile; the reply that sets it
working again waits for a free slot.

The sessions work in the project's departments: plan sessions in planning, builds in engineering and reviews in qa
(DEPARTMENTS). A department's load (workflow_v2._load) counts the items of these sessions against its WIP limit
where one is set, and the Departments page lists them.

Each tick also reads each tool's plan usage from the container (Claude's from its status line, or from a short turn
when no Claude session ran for 15 minutes, Codex's from its account and agy's from its /quota command) and keeps the
tools within the board's usage ceiling (usage_limit.usage_ceiling, set under Operations): new work goes to a tool
below it, a working session whose tool reaches it is handed over to another tool, and with every tool at the ceiling
nothing starts and a stalled session waits for a usage window to reset instead of pinging the owner. agy's ceiling
is 100%: the owner allows all of the Google AI Pro plan.

Publishing is the owner's standing instruction, with one rule: no commit or pull request credits Claude or
another AI as a co-author. The container's commit-msg hook (gemba/agents/agent_host/commit-msg) drops such lines, and
gemba-session publish refuses a branch or pull request text that still has one. The board then puts the pull request in the merge
queue once its checks pass, and closes the item when it merges: the agents merge, not the owner.

Every open pull request on the repository that the board did not publish gets an item, "Review PR #N: <title>", whose origin
is the pull request's address at its head commit, so a second tick adds none; when the contributor pushes after the
review is done, a new item reviews the new commits. The agents review contributors' work as the project's
maintainer. It is planned like any item, and its build session is the review: it reads the change,
then approves and queues it, asks for changes or closes it kindly, as gemba/agents/agent_host/common.md says. Its done
report closes the item. Drafts count; the canary (a canary/ branch, which must stay red) does not.

A project's agents build in one repository and send each pull request to one work branch (Autopilot.target). The
repository is the first one that the project is registered with. The work branch is a setting of the autopilot.

The sessions run on the agent container, which the board reaches only through gemba/agents/agent_host/gemba-session
(the forced command of the board's SSH key). Agents report through the Gemba plugin, gemba/agents/agent_host/gemba_plugin.py.
"""
import argparse
from contextlib import closing
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
import base64
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import statistics
import subprocess
import threading
import time
from uuid import uuid4

from gemba.notices import factory_alerts
from gemba.agents import factory_qa, model_choice
from gemba.work import improvement
from gemba.agents.usage_limit import usage_ceiling, usage_warning
from gemba.work.ledger import PLAN_FIELDS, Ledger, LedgerConflict, _row
from gemba.agents import nodes
from gemba.agents import settings as limits
from gemba.work.roadmap import forecast, plan_order
from gemba.measures.upstream import public_id
from gemba.work.workflow_v2 import SPLIT_STATES, Workflow, _load, _table

ACTOR = "autopilot"
LEAD = "factory-lead"  # the factory chat's lead (factory_chat.py)
QUIET_SECONDS = 300
# The line that Claude Code shows when a model reached its own usage limit, on a computer whose time zone is UTC:
# "You've hit your Fable limit · resets Dec 5, 9am (UTC)". Without a date, the limit resets in the next 24 hours.
MODEL_LIMIT = re.compile(r"You've hit your (\w+) limit · resets "
                         r"(?:([A-Z][a-z]{2}) (\d{1,2}), )?(\d{1,2})(?::(\d\d))?(am|pm) \(UTC\)")
MAX_SESSIONS_LIMIT = 6
# The branch that each pull request goes to, until the owner sets another one for the project.
WORK_BRANCH = "dev"
# The item that the board adds for a repository with no automatic check (add_ci_item).
CI_ITEM_ORIGIN = "board:ci-setup"
CI_ITEM_TITLE = "Add automatic checks (CI) to the repository"
CI_ITEM_TEXT = (
    "The repository has no automatic checks. Add a GitHub Actions workflow that runs on each pull request and on "
    "each push to the work branch. Give it one job for each check that the project can run now: the tests, the "
    "linter, the type check and the build. Add a check of the complexity of each function that fails only for new "
    "code above the limit. Use only free tools that run in the workflow. Do not add a service that needs an account, "
    "a key or a payment. Keep each job short, because GitHub Actions can cost money for a private repository.\n\n"
    "The board added this item because the repository had no automatic check. To stop this for a project, set "
    '"Agents add automatic checks (CI)" to 0 on the Settings page.')
# V1 to-dos that stay out of any automated run (the same three as web.PRESERVED_TODOS).
PROTECTED_TODOS = (474, 488, 495)
OPEN_STATES = ("working", "needs_you", "finished")
# 1 when an owner's reply to a session without a slot waits for a free agent slot (_deliver_reply). The pages then
# say that the reply waits, not that the agent waits for the owner. A stop or an accept is delivered in the next tick.
REPLY_WAITS = ("(agent_sessions.state IN ('needs_you','finished') AND EXISTS(SELECT 1 FROM agent_requests r "
               "WHERE r.session_id=agent_sessions.id AND r.kind='reply' AND r.done_at IS NULL)) AS reply_waits")
# The department each kind of session works in.
DEPARTMENTS = {"plan": "planning", "build": "engineering", "review": "qa"}
# ---- The rules of the first owner for single tools. They are the policy of that owner and not facts of a tool, so they are not in
# the harness files. A tool that is not named here needs no line. A later change can make each one a setting. ----
# New work goes to the tool that used the smallest part of its plan, then to the tool with the fewest open sessions;
# a tie goes to the first in this order (see _pick_tool). A tool that is not named comes after these.
TIE_ORDER = ("claude", "codex", "agy", "opencode")
# A tool that runs its usual model does each kind of work (model_choice.KINDS). OpenCode is the exception: its usual
# model (agent_host/harnesses/opencode.sh, harness_default) is DeepSeek V4.1 Flash, a small model. It does only a
# small build, which a powerful model planned; only powerful models plan and review. When the board chooses a model
# of the tool by its scores (model_choice.py), the scores decide and this does not apply.
USUAL_WORK = {"opencode": ("small_build",)}
# The usage ceiling of a tool that does not have the ceiling of the board (usage_limit.usage_ceiling), in percent.
# agy: the owner allows all of the Google AI Pro plan.
OWN_CEILING = {"agy": 100}
# ---- The end of the rules for single tools. ----
# The tools: each has one harness file, agent_host/harnesses/<tool>.sh, which the session script loads. To add a tool,
# add its file (agent_host/harnesses/README.md).
TOOLS = tuple(sorted((path.stem for path in (Path(__file__).resolve().parent / "agent_host" / "harnesses").glob("*.sh")),
                     key=lambda tool: (TIE_ORDER.index(tool) if tool in TIE_ORDER else len(TIE_ORDER), tool)))
TOOLS_SECONDS = 600  # the board asks the agent host for its tools this often
UPDATE_SECONDS = 86400  # the board starts the update command of each tool this often
# The minutes of each usage window that gemba-session reports by name, as for Claude Code, Antigravity and OpenCode.
# Only OpenCode has a window of a month, which counts as 30 days here. A reading in the form of Codex gives the length
# of each window (agent_host/harnesses/README.md has the two forms).
WINDOWS = {"five_hour": 300, "seven_day": 10080, "month": 43200}

_SESSION_COLUMNS = """(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, work_id INTEGER NOT NULL, name TEXT NOT NULL,
  purpose TEXT NOT NULL CHECK(purpose IN ('plan','build','review')), tool TEXT NOT NULL,
  state TEXT NOT NULL CHECK(state IN ('working','needs_you','finished','stopped','closed')),
  reason TEXT NOT NULL DEFAULT '', since REAL NOT NULL DEFAULT 0,
  report TEXT NOT NULL DEFAULT '', report_status TEXT NOT NULL DEFAULT '', report_at REAL NOT NULL DEFAULT 0,
  tail TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, updated_at TEXT NOT NULL,
  -- The model and the effort that the board chose; '' when the tool runs its usual model.
  model TEXT NOT NULL DEFAULT '', effort TEXT NOT NULL DEFAULT ''
)"""
_SCHEMA = f"""
CREATE TABLE IF NOT EXISTS autopilot_settings(
  project TEXT PRIMARY KEY, enabled INTEGER NOT NULL CHECK(enabled IN (0,1)), max_sessions INTEGER NOT NULL,
  owner TEXT NOT NULL, updated_at TEXT NOT NULL, branch TEXT NOT NULL DEFAULT '{WORK_BRANCH}',
  plan TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS agent_sessions{_SESSION_COLUMNS};
CREATE TABLE IF NOT EXISTS agent_requests(
  id INTEGER PRIMARY KEY, session_id INTEGER NOT NULL REFERENCES agent_sessions(id),
  kind TEXT NOT NULL CHECK(kind IN ('reply','stop','accept')), body TEXT NOT NULL, actor TEXT NOT NULL,
  created_at TEXT NOT NULL, done_at TEXT, result TEXT
);
CREATE TABLE IF NOT EXISTS agent_usage(
  tool TEXT NOT NULL, window_minutes INTEGER NOT NULL, used_percent REAL NOT NULL, resets_at REAL NOT NULL,
  observed REAL NOT NULL, PRIMARY KEY(tool, window_minutes)
);
-- The agent host's latest report of each tool that its session script can start. `signed_in` is NULL for a tool that
-- cannot tell. `title` is the name of the tool for people; '' from a session script that reports none. `plugin` tells
-- whether the report plugin is registered in the tool; NULL when the tool cannot tell.
CREATE TABLE IF NOT EXISTS agent_tools(
  tool TEXT PRIMARY KEY, installed INTEGER NOT NULL, version TEXT NOT NULL, signed_in INTEGER, observed REAL NOT NULL,
  title TEXT NOT NULL DEFAULT '', plugin INTEGER
);
-- Each update of a tool that the board started. `result` is the text that the Departments page shows.
-- The result of a failed update starts with "Failed"; the page then warns that a person must update the tool.
-- The tokens that each tool used on each UTC day, as gemba-session tokens counted them at the time `observed`.
CREATE TABLE IF NOT EXISTS agent_tokens(
  tool TEXT NOT NULL, day TEXT NOT NULL, tokens INTEGER NOT NULL, observed REAL NOT NULL, PRIMARY KEY(tool, day)
);
CREATE TABLE IF NOT EXISTS agent_tool_updates(tool TEXT NOT NULL, tried REAL NOT NULL, result TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS agent_waits(
  session_id INTEGER NOT NULL REFERENCES agent_sessions(id), work_id INTEGER NOT NULL,
  PRIMARY KEY(session_id, work_id)
);
-- One row for each department that the size rule touched: see _size_departments. `approved` is the size that the
-- owner allowed. `request` is the work item that asks the owner for another size; Approve sets `ask_size` and
-- `ask_total`.
CREATE TABLE IF NOT EXISTS department_sizes(
  project TEXT NOT NULL, role TEXT NOT NULL, approved INTEGER, short_since REAL, idle_since REAL,
  request INTEGER, ask_size INTEGER, ask_total INTEGER, ask_after REAL NOT NULL DEFAULT 0,
  note TEXT NOT NULL DEFAULT '', noted_at TEXT NOT NULL DEFAULT '', PRIMARY KEY(project, role)
);
-- The items that an item waits for before any session starts on it: the part before it in a split, and the GF-n
-- items that its approved plan names on the marked first line of dependencies. See _waiting_items.
CREATE TABLE IF NOT EXISTS work_blockers(
  project TEXT NOT NULL, work_id INTEGER NOT NULL, blocker INTEGER NOT NULL, PRIMARY KEY(project, work_id, blocker)
);
-- The size of the build of an item, as the plan session reported it: a key of model_choice.SIZES.
CREATE TABLE IF NOT EXISTS build_sizes(
  project TEXT NOT NULL, work_id INTEGER NOT NULL, size TEXT NOT NULL, PRIMARY KEY(project, work_id)
);
""" + factory_alerts.SCHEMA + model_choice.SCHEMA + limits.SCHEMA
# A session that the nudge or the restart did not help. It holds no slot and no tool, and it needs no reply from the
# owner, so it blocks nothing. The autopilot starts it again RETRY_SECONDS later: see _retry_stalled.
STALLED = "Stopped before it finished: the autopilot starts it again each 30 minutes"
RETRY_SECONDS = 1800
# The size of a department (see _size_departments). These are first values: no measurement is behind them yet.
# A department is short when work waits for it and it can start no more. After the setting department_short_minutes
# it asks for one more agent. A department is idle when it has a free agent and no work waits. After the setting
# department_idle_hours it asks to remove one agent. After the owner declines a request for another size, the
# autopilot does not ask again for the setting size_declined_days (settings.py).
# shortcut: Decline of a smaller size also stops a request for a larger size, add a time for each kind when that hurts.
# The title of a request for another size of a department starts with this. My actions shows Approve and Decline
# with it.
SIZE_REQUEST = "Department size: "
DEPARTMENT_NAMES = {"planning": "Planning", "engineering": "Engineering", "qa": "Quality checks"}
# A tool that did not start a session, or whose session stalled, is held for this time: it is the last choice for new
# work, so a tool that is denied loses its work to another tool. The open alert "tool/<tool>" is
# the hold. It closes when a session of the tool reports, and after this time the tool gets work as usual again.
HOLD_SECONDS = 86400
MODELS_NOT_READ = "models/read"  # the key of the alert for a read of the Artificial Analysis data that failed
# The alert for the owner when no tool starts a session, a full disk on the agent host say. The autopilot stays on.
NO_START = "New agents cannot start"
# Most of an agent's "blocked" reports and a plan's product questions are not the owner's to answer. So the first one
# goes back to the agent, and only the next one reaches the owner.
SENT_BACK = "Asked for the owner: the autopilot sent it back once"
NOT_MERGED_YET = "Not merged yet"  # the reason when the autopilot moves a done item back because its pull request is not merged
SEND_BACK = ("Gemba board: the board did not give your report to the owner. The owner decides only the direction of the roadmap, "
             "and does only the steps that only the owner can do: a repository setting, a sign-in, a sudo command, deleting data. "
             "Check your report against that rule. If the rule does not apply, decide it yourself by the roadmap and "
             "the plan, say why in your next report, and carry on (a plan: report done with an empty product_question). "
             "If you wait for other board items, report blocked with blocked_by; for a time, with wait_until. "
             "If the rule applies, send the same "
             "report again: the board then gives it to the owner.")
# The parts of an agent's request to the owner (the report tool's `request`). The board writes the owner's action from
# them, one part on each line: the decision, the background, the recommendation, what each button does. So each
# request tells the owner in plain words what to do and why (an action gave no context).
REQUEST_FIELDS = ("decision", "background", "recommendation", "mark_done", "reply")
DECISION_WORDS = 25
# Marks of technical language: code marks, a path, an issue or pull request number, a board item number.
# shortcut: these marks do not find each technical word; use a model to judge the text when that costs the owner time.
TECHNICAL = re.compile(r"[`_/\\]|#\d|GF-\d")
NOT_CLEAR = "Asked for the owner: the request did not have the board's form, so the autopilot sent it back"
SEND_BACK_NOT_CLEAR = ("Gemba board: the board did not give your report to the owner, because {fault}. Report again with "
                       "`request`: decision (one sentence of " + str(DECISION_WORDS) + " words or fewer: what the owner "
                       "must decide or do), background (what this is about and why the owner gets it, with the name of each "
                       "thing that you speak of), recommendation (what you recommend, and why), mark_done (what you "
                       "do when the owner presses Mark done and writes no reply) and reply (what the owner can write in a reply, "
                       "and what you do then). Write these five parts in everyday words for a person who does not write "
                       "software: no names of code, files, branches, checks or tools, and no item or pull request "
                       "numbers. The technical details go in the summary.")
# The second report in a row without the board's form. The same answer each minute uses the tool's plan for nothing,
# so the session waits RETRY_SECONDS for the next try, and the owner gets an alert.
NOT_CLEAR_AGAIN = "Asked for the owner again without the board's form: the autopilot asks again in 30 minutes"
# Added to the fault of SEND_BACK_NOT_CLEAR when the report named items in blocked_by and the session cannot wait for
# them. Without it the agent sends the same blocked_by again, because it believes that the board makes it wait.
NO_WAIT = (". The board cannot make you wait for {items}: each is finished on the board, or no agent works on it, or "
           "it waits for your item. Do not send blocked_by with these items again. If their work is not on the branch, "
           "do what your task needs yourself, or report blocked with wait_until when you wait for work outside the board")
# "Mark done" on a request of a session that waits for a reply. Without this message the session waits for ever.
NO_ANSWER = ("Gemba board: the owner pressed Mark done on your request and wrote no reply. Do what your request said for "
             "Mark done. If you asked for a step, check first that it is done. Then carry on.")
# A publish that the host refuses with this word fails each time until the build repairs its work (gemba-session).
REFUSED = "refused: "
# What the autopilot tried by itself first. Each is tried once, until the session works again for five minutes.
NUDGED = "Quiet for five minutes: the autopilot nudged it"
RESTARTED = "Ended without reporting done: the autopilot restarted it"
# An agent that waits for a long command of its own has a screen that does not change, the same as a tool that does
# not work. Its progress report tells the two apart: text on the screen does not, because a tool that refuses work
# prints text too.
# shortcut: an agent that waits gets this message each five minutes, add a wait time to the report when that costs
# too much.
NUDGE = ("Gemba board: nothing has happened in this session for five minutes. Carry on with your task. If you wait for "
         "a command of your own that still runs, report progress with the gemba plugin's report tool and name the "
         "command. To wait for a time, report blocked with wait_until and end the wait in the session. If you wait "
         "for something else, report it (question or blocked). When this session stays silent "
         "for five more minutes and you do not report, another tool takes over this task and this session ends.")
# Codex, Antigravity and OpenCode keep the screen busy while a command runs, so a command that hangs never makes the
# session quiet. A working session that did not report for REPORT_SECONDS gets ASK_FOR_REPORT. When it does not
# report within ANSWER_SECONDS, the board starts it again, and that ends the command (GF-283, 2026-12-04: a Codex
# session slept six days in a slot, and the board saw no fault).
REPORT_SECONDS = 3 * 3600
ANSWER_SECONDS = 3600
NO_REPORT = "No report for three hours: the autopilot asked for one"
ASK_FOR_REPORT = ("Gemba board: this session did not report for three hours. Report progress with the gemba plugin's "
                  "report tool: what you do now, and when it ends. To wait for a time or for a long command, report "
                  "blocked with wait_until and end the wait in the session: the board wakes you at that time. When "
                  "you do not report within an hour, the board starts this session again, and that ends the command "
                  "that runs.")
REPORT_RESTART = ("Gemba board: the board started this session again, because it did not report for four hours. The "
                  "command that ran has ended. Carry on with your task. Do not wait in the session for a time or for a "
                  "long command: report blocked with wait_until, and the board wakes you at that time.")
RESTART = ("Gemba board: this session ended before you reported done. Carry on with your task where you left off, "
           "and report done when it is finished.")
TO_REVIEW = "Reported done: a review starts next"
CHANGES = "Changes requested"
CHANGES_AND_CONTINUED = "Changes requested, and the owner let the build continue"  # no longer counts as a round
NOT_PUBLISHED = "Approved, but the branch could not be published"
# The board publishes again each minute, so a failure is a factory alert only when it lasts.
PUBLISH_PATIENCE = 1800
STILL_NOT_PUBLISHED = "Approved, but the branch could not be published for 30 minutes"
MERGING = "Published: waits for its checks"
# GitHub sometimes starts no check for a new pull request (GF-541, 2026-12-02). The board then closes the pull request
# and opens it again one time, and GitHub starts the checks.
CHECKS_STARTED_AGAIN = "Published: the board started its checks again"
QUEUED = "In the merge queue"
NO_CHANGE = "Approved: no code change to publish"
# A build whose pull request still did not merge after the setting merge_tries of approved reviews gets an alert, and
# the board sends it back again. After the setting merge_stop the board stops: the build is finished with NOT_MERGED
# and goes on only after the owner's reply. Without a stop, an agent that cannot correct the fault uses up the plan of
# its tool. The owner changes these numbers on the Settings page (settings.py).
STOPPED = ("The board stopped the work on this item, so that the agent does not use up the plan of its tool. Other work "
           "goes on. To start it again, reply to the session on the item page.")
NOT_MERGED = "Not merged after the limit of approved reviews"
PLAN_NEEDS_OWNER = "Reported done"
REVIEW_LIMIT = "The limit of reviews that asked for changes"
# A finished session with one of these reasons goes on only after the owner's word. "Mark done" on its request is that
# word too: without it the item would have no request and no agent.
OWNER_DECIDES = (PLAN_NEEDS_OWNER, REVIEW_LIMIT, NOT_MERGED)
BOARD_ASKED = ("Gemba board: the board gave the owner this request about your work:\n\n{request}\n\nThe owner marked it done and "
               "wrote no reply. Decide it yourself by the roadmap and your plan, do the work that it needs, and report "
               "again.")
# The work branch's rules ask for a check that no pull request reports. Only the owner can change the rules.
MISSING_CHECK = ('the pull requests cannot merge. The rules of {branch} ask for the check "{check}", and no pull request '
                 "reports a check of that name. Correct the name in the rules of {branch} or in the workflow. The board "
                 "tries each pull request again each minute.")
# A repository with checks reports the first one seconds after the publish. After this wait, it has none.
NO_CHECK = ("the pull requests cannot merge. The board merges a pull request only after its checks pass, and the pull "
            "requests of {repository} report no check. Add a check that runs on each pull request to {branch}. The board "
            "tries each pull request again each minute.")
# A session can wait for other items. It holds no slot, the items it waits for start first, and
# the board wakes it when each of them has left these states.
UNFINISHED = ("needs_triage", "ready", "active")
# The start of the list of items that an item waits for, for example "Waits for board items: GF-12, GF-15."
WAITS_FOR = "Waits for board items: "
# Only the list right after WAITS_FOR counts: "GF-12", "GF-12, GF-15", "GF-12, and GF-15", "GF-12 & GF-15" or
# "GF-12 and GF-15". A GF number in a later sentence on the same line is background, for example "GF-3 is done, and
# GF-6 and GF-7 do not block".
WAITS_LIST = re.compile(
    r"Waits for board items:\s*(?:GF-\d+(?:\s*(?:,\s*(?:and\s+|&\s*)?|;\s*(?:and\s+|&\s*)?|and\s+|&\s*)GF-\d+)*)")
WAITS = "Waits for {items}"
# A session can wait for a time (the report tool's wait_until), for example the end of a comment period. It holds no
# slot, and the board wakes it at that time. Without this wait, an agent slept in its session and held a slot for days.
WAITS_UNTIL = "Waits until {time} UTC"
WAIT_DAYS = 30  # the report tool's limit (gemba_plugin.WAIT_DAYS)
# The QA lead ends a wait for a time that no outside person needs ("make the timing less").
WAIT_ENDED = ("Gemba board: the factory QA lead ended your wait for a time: {why} Read the state again (the item, its "
              "issue, its pull request and {branch}), and carry on with your task. When you still cannot go on, "
              "report blocked again with the earliest time at which you can.")
WAIT_OVER = ("Gemba board: the time that you waited for has come. Read the state again (the item, its issue, its pull "
             "request and {branch}), and carry on with your task.")
# The pull requests that a request of each size needs, for the roadmap days. A request without a plan has no size yet
# and counts as normal.
PULL_REQUESTS = {"small": 1, "normal": 3, "large": 6}
WOKEN = ("Gemba board: you waited for other work, and that wait is over: {items}. The work of an item that is not "
         "done is not in {branch}, and the factory does not work on that item now: do not build on it, and decide by "
         "your plan how to go on without it. Carry on with your task. A build session first runs git fetch origin "
         "{branch} and merges origin/{branch} into its branch. If your pull request is open, read its checks (gh pr checks), "
         "fix what still fails, and report done again.")
# The same check that fails on this many of the board's pull requests at once is a problem on the work branch, not in each of them.
SHARED_FAILURES = 3
SHARED_TITLE = "Shared failure: the check '{check}' fails on several pull requests"
SHARED_DETAIL = """The check '{check}' fails on these pull requests of the board at the same time:
{urls}

So the cause is probably on {branch} or in the repository's rules, not in each pull request. The builds of these
pull requests wait for this item. The board wakes them when this item is done or closed, and each one then merges
{branch} and runs its checks again.

Find the cause: read the failed check's log on one pull request. When another board item already fixes the cause,
report blocked with blocked_by set to that item, so that this item waits for it. When only the owner can fix it (a
repository setting), report blocked with the exact step. Otherwise plan the fix here."""
APPROVAL = "Decided by the autopilot as the plan recommends: it needs no product decision (the owner's standing instruction)"
# The triage state each recommendation becomes. Triage has no Done, so work a plan finds already done is declined.
TRIAGE_STATE = {"ready": "ready", "deferred": "deferred", "declined": "declined", "duplicate": "duplicate",
                "already_done": "declined"}
# Old items that were set aside with no next step come back to New requests this many in each minute, and only while
# no other item waits for a plan, so the plans do not flood the planning department.
RETURN_EACH = 3
RETURNED = "Back in New requests: the board sets no item aside without a next step"
RETURNED_MESSAGE = ("This item was set aside with no next step ({state}). Its last reason: {reason}\n\nThe board sets "
                    "no item aside any more. Plan it again: recommend ready, a deferral with a date, or declined. "
                    "When it waits for other board items, report blocked with blocked_by.")
GROUP_WAITS = "Back in New requests: it groups other items and waits for them ({items})"
# The start of the owner's request for a board project of another repository. One request for each repository is enough.
ADD_PROJECT = "Add a board project for "
STOPPED_ACTION = ("You stopped the agent of GF-{id}, so the board does not plan it again by itself. When you press "
                  "Mark done: an agent plans the item again. To end the work, decline the item on its page.")
PLAN_SENT_BACK = "The board could not use the plan: the autopilot sent it back"
PLAN_SENT_BACK_AGAIN = "The board could not use the plan: the autopilot sent it back two times"
ASKED_FOR_PLAN = "Reported done without the board's plan fields: the autopilot asked for them"
ASK_FOR_PLAN = ("Gemba board: your done report has no plan, so the board cannot approve it. Report done again with the "
                "gemba plugin's report tool and fill in its plan argument: every field, as the tool describes it.")
HANDED_OVER = "Handed over from {old}"
HANDOVER = ("\n\nGemba board: you take over this task from a {old} session that stopped before it finished. "
            "Its work so far is in this worktree: read git status, git diff and git log origin/{branch}..HEAD before you go "
            "on. The end of its screen:\n\n{tail}")
ANSWER = ("\n\nIts last report to the owner:\n\n{report}\n\nThe owner's answer, which you now act on:\n\n{answer}")
AT_LIMIT = "Every agent tool is at the usage ceiling: it waits for a usage window to reset"
# An item whose origin is a pull request at one commit is a maintainer's review of that pull request.
PULL_REQUEST = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)/commits/([0-9a-f]{40})")
# A canary pull request runs from a canary/ branch and must stay open, red and unmerged.
CANARY = "canary/"
REVIEWED = "Reviewed the pull request"
MERGE_REFUSED = "Approved the pull request, but the board could not merge it"
NOT_MERGED_REVIEW = ("Gemba board: you approved the pull request, but the board could not merge the commit that you "
                     "reviewed: {refusal}. When the cause is gone, for example the checks passed, report done with "
                     "verdict approve again. When the head commit changed, review the new commit first. When the "
                     "pull request cannot merge as it is, ask for the change on the pull request and report done with "
                     "verdict changes.")


def repository_names(text):
    """The owner/name repositories in an agent's free text, or the whole text when it names none."""
    return set(re.findall(r"[\w.-]+/[\w.-]+", text.lower())) or {text.strip().lower()}


class HostError(Exception):
    """The agent container refused or failed a request."""


class Host:
    """The machine that runs the agent sessions, through its session script (agent_host/gemba-session).
    `command` starts the script: the script's path on the board's own machine, or the ssh call to a node, where the
    board's SSH key runs only that script (nodes.agent_command)."""

    def __init__(self, command):
        self.command = command

    def run(self, *words, stdin="", timeout=90):
        try:
            done = subprocess.run([*self.command, " ".join(words)], input=stdin, capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise HostError(f"no answer in {timeout} seconds") from exc
        if done.returncode:
            raise HostError(done.stderr.strip()[-300:] or f"exit {done.returncode}")
        return done.stdout

    def list(self):
        """(the container's clock, {session name: last activity}) for every factory session."""
        lines = self.run("list").splitlines()
        try:
            now = float(lines[0].split()[1])
            activity = {}
            for line in lines[1:]:
                name, at = line.split()
                activity[name] = max(activity.get(name, 0), float(at))
        except (ValueError, IndexError) as exc:
            raise HostError(f"the list of sessions is not readable: {exc}") from exc
        return now, activity

    def start(self, name, tool, prompt, repository, branch, model=None, effort=None):
        """Starts a session in a new worktree of `repository`, made from `branch`, or in the worktree that the
        session of this name has. With no `model`, the tool runs its usual model and effort."""
        self.run("start", name, tool, repository, branch, *([model, effort] if model else []), stdin=prompt)

    def tail(self, name):
        return self.run("tail", name)

    def result(self, name):
        text = self.run("result", name).strip()
        return json.loads(text) if text else None

    def send(self, name, text):
        self.run("send", name, stdin=text)

    def resume(self, name, tool, text):
        self.run("resume", name, tool, stdin=text)

    def stop(self, name):
        self.run("stop", name)

    def close(self, name):
        self.run("close", name)

    def publish(self, name):
        """Pushes a reviewed build's branch and opens its pull request; returns the pull request's address, or "none"
        when the branch has no commits beyond the work branch and was never published."""
        return self.run("publish", name).strip()

    def pr_state(self, name):
        """A published build's pull request, as GitHub names them: url, state (OPEN, MERGED or CLOSED), mergeable
        (MERGEABLE, CONFLICTING or UNKNOWN), isInMergeQueue and checks (the rollup of its checks, SUCCESS say)."""
        return json.loads(self.run("pr-state", name))

    def enqueue(self, name):
        """Puts a published build's pull request in its work branch's merge queue. Where the work branch has no merge
        queue, the host merges the pull request at once."""
        self.run("enqueue", name)

    def merge_pr(self, repository, number, commit):
        """Merges a pull request that a maintainer review approved at `commit`: through the merge queue of its work
        branch, or at once where the branch has no queue. The host refuses when the pull request is not open, has
        another head commit, has checks that did not pass or conflicts."""
        self.run("merge-pr", repository, number, commit)

    def close_pr(self, name):
        """Closes the open pull request of a build, when an earlier publish opened one."""
        self.run("close-pr", name)

    def restart_checks(self, name):
        """Closes the open pull request of a published build and opens it again, so that GitHub starts its checks."""
        self.run("restart-checks", name)

    def set_secret(self, repository, name, value):
        """Sets a GitHub Actions secret of the repository. The value goes on stdin, never on a command line."""
        self.run("set-secret", repository, name, stdin=value)

    def check(self, repository, branch):
        """What the set-up page shows of this machine: {"git", "tmux", "forge": {"program", "signed_in",
        "repository", "push", "branch", "commit", "ci"}}, as gemba-session check prints it. "commit" is the newest
        commit of the branch. Each other value is true or false."""
        return json.loads(self.run("check", repository, branch))

    def source(self, repository, branch):
        """The files of the branch as a .tar.gz archive in base64, as gemba-session source prints it."""
        # shortcut: the whole archive is in memory; send it as a file when a repository is too large for that.
        return self.run("source", repository, branch, timeout=300)

    def quality(self, repository, branch):
        """{"runs": the automatic checks of the newest commit of the branch, "alerts": the levels of the open security
        alerts or None}, as gemba-session quality prints it."""
        return json.loads(self.run("quality", repository, branch, timeout=120))

    def pull(self, repository, branch):
        """Make the copy of the project on the machine the same as the work branch on GitHub. Returns its commit."""
        return self.run("pull", repository, branch, timeout=300).strip()

    def files(self, repository, branch, action, **request):
        """The files of the project on the machine, for the Code page: `action` is list, read, raw or save, and the
        answer is what agent_host/project_files.py prints for it."""
        return json.loads(self.run("files", repository, branch, action, stdin=json.dumps(request), timeout=120))

    def plan_file(self, upload, name, content):
        """Keep one file of an uploaded plan on the machine, in ~/gemba-plans/<upload>. `content` is bytes."""
        self.run("plan-file", upload, name, stdin=base64.b64encode(content).decode(), timeout=300)

    def install_plugin(self, tool):
        """Register the report plugin of the board in the tool. A second call changes nothing."""
        self.run("install-plugin", tool)

    def open_prs(self, repository):
        """{"open": the repository's open pull requests (number, title, url, headRefName, headRefOid, author),
        "published": the branches that the board published there}, as gemba-session open-prs prints it."""
        return json.loads(self.run("open-prs", repository))

    def report_log(self, name):
        """The session's reports, oldest first, as gemba-session report-log prints the end of its log. A line that is
        not JSON is left out: the log can begin in the middle of a line."""
        reports = []
        for line in self.run("report-log", name).splitlines():
            try:
                reports.append(json.loads(line))
            except ValueError:
                continue
        return [r for r in reports if isinstance(r, dict)]

    def usage(self):
        """Each tool's latest plan usage, as gemba-session usage reports it."""
        return json.loads(self.run("usage"))

    def tools(self):
        """Each tool that the session script can start: installed, version and signed_in, as gemba-session tools
        reports it."""
        return json.loads(self.run("tools"))

    def tokens(self):
        """The tokens that each tool used on each of the last days, as gemba-session tokens reports them."""
        return json.loads(self.run("tokens"))

    def update(self, tool):
        """Run the tool's own update command. A download can take minutes, so this waits longer than the other calls."""
        self.run("update", tool, timeout=300)

    def chat(self, prompt, repository="", branch=""):
        """The factory lead's answer as it streams: opencode's JSON event lines. `prompt` is the whole text that
        gemba-session chat reads: the instructions, the board's state, the conversation and the owner's new message.
        With a repository and its work branch, the script first pulls the copy of the project that the lead reads."""
        process = subprocess.Popen([*self.command, "chat", *([repository, branch] if repository else [])], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        # gemba-session chat gives each of its models a time limit, and all of them together take less than this.
        timer = threading.Timer(300, process.kill)
        timer.start()
        try:
            process.stdin.write(prompt)
            process.stdin.close()
            yield from process.stdout
            if process.wait() == -signal.SIGKILL:
                raise HostError("the agent container gave no answer in five minutes")
            if process.returncode:
                raise HostError(process.stderr.read().strip()[-300:] or f"exit {process.returncode}")
        finally:
            timer.cancel()
            process.kill()  # the page closed early: the answer is not needed


def _refuse_agent(actor):
    """Only the owner closes, answers, approves or declines the owner's actions: the autopilot, the factory lead, the factory QA
    lead and each agent session (gf-12, gf-12-plan) never do, whatever path they take."""
    if actor in (ACTOR, LEAD, factory_qa.NAME) or re.fullmatch(r"gf-\d+(-\w+)?", actor):
        raise LedgerConflict(f"{actor} is an agent: only the owner can close, answer, approve or decline an action")


def is_proposal(work):
    """A proposal that waits for the owner's approval: an improvement (_propose) or another size of a department
    (_ask_for_size). It is in "Needs a look first" (discovery): no agent plans an item there, and its open action
    in My actions has Approve and Decline."""
    return work["state"] == "discovery" and work["title"].startswith(("Improvement: ", SIZE_REQUEST))


def _now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def named_waits(text):
    """The GF numbers of the list right after WAITS_FOR in a text that starts with it, or none. Only that list counts: a
    GF number in a later sentence, on the same line or not, is background and makes no wait."""
    if not text.startswith(WAITS_FOR):
        return []
    match = WAITS_LIST.match(text)
    return [int(n) for n in re.findall(r"GF-(\d+)", match.group(0))] if match else []


def plan_gated(work):
    """The items whose text starts with WAITS_FOR and names an item that is not done. Such an item waits from its first
    minute. An item set aside is not done: a phase of a plan must not start because its gate was set aside."""
    not_done = {w["id"] for w in work if w["state"] != "done"}
    return {w["id"] for w in work if not_done & set(named_waits(w["detail"]))}


def _holds_slot(state):
    """Only a working session holds one of the max_sessions slots. A session that waits for the owner holds none, so
    other work goes on. A stalled session holds none also. When a stalled session works again
    by itself, the count can pass max_sessions; no session starts until it is below again."""
    return state == "working"


def department_work(db, project, role):
    """The items the autopilot's sessions hold in a department: those of its sessions that hold a slot."""
    purpose = next((p for p, r in DEPARTMENTS.items() if r == role), None)
    if purpose is None or not _table(db, "agent_sessions"):
        return set()
    rows = db.execute("SELECT work_id,state FROM agent_sessions WHERE project=? AND purpose=?", (project, purpose))
    return {r["work_id"] for r in rows if _holds_slot(r["state"])}


def _object(value):
    return value if isinstance(value, dict) else {}


def readings(usage):
    """The container's usage report as agent_usage rows, (tool, window_minutes, used_percent, resets_at, observed):
    one per usage window it has a reading of. Times are seconds since the epoch."""
    # A reading has one of two forms. The first names its windows (WINDOWS) and tells its time in seconds. For
    # OpenCode it can have the week and the month, and no 5 hours.
    reports = {tool: _object(report) for tool, report in _object(usage).items()}
    rows = []
    for tool, report in reports.items():
        for window, minutes in WINDOWS.items():
            reading = _object(report.get(window))
            rows.append((tool, minutes, reading.get("used_percentage"), reading.get("resets_at"), report.get("at")))
    # The second form is that of Codex: the windows "primary" and "secondary" tell their length, and the time is text.
    for tool, report in reports.items():
        at = report.get("at")
        observed = datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp() if isinstance(at, str) else None
        for window in ("primary", "secondary"):
            reading = _object(report.get(window))
            rows.append((tool, reading.get("window_minutes"), reading.get("used_percent"), reading.get("resets_at"), observed))
    # A window without a reading, or with a value that is not a number, is left out.
    return [row for row in rows if all(type(value) in (int, float) for value in row[1:])]


class Autopilot:
    def __init__(self, ledger, host=None, qa_lead=False):
        self.ledger = ledger
        self.host = host
        self.qa_lead = qa_lead  # the factory QA lead runs (factory_qa.py). main() turns it on.
        self.read_models = model_choice.read  # a test puts a stand-in here
        self._prs = {}  # each pull request's state, read once in a tick
        with closing(ledger._connect()) as db, db:
            db.executescript(_SCHEMA)
            db.executescript(factory_qa.SCHEMA)  # here and not in _SCHEMA: factory_qa imports this module
            if "branch" not in [c[1] for c in db.execute("PRAGMA table_info(autopilot_settings)")]:
                db.execute(f"ALTER TABLE autopilot_settings ADD COLUMN branch TEXT NOT NULL DEFAULT '{WORK_BRANCH}'")
            if "plan" not in [c[1] for c in db.execute("PRAGMA table_info(autopilot_settings)")]:
                db.execute("ALTER TABLE autopilot_settings ADD COLUMN plan TEXT NOT NULL DEFAULT ''")
            for column in ("model", "effort"):
                if column not in [c[1] for c in db.execute("PRAGMA table_info(agent_sessions)")]:
                    db.execute(f"ALTER TABLE agent_sessions ADD COLUMN {column} TEXT NOT NULL DEFAULT ''")
            if "active_at" not in [c[1] for c in db.execute("PRAGMA table_info(qa_lead)")]:
                db.execute("ALTER TABLE qa_lead ADD COLUMN active_at REAL NOT NULL DEFAULT 0")

    def _db(self):
        db = self.ledger._connect()
        db.row_factory = lambda cursor, row: {c[0]: v for c, v in zip(cursor.description, row)}
        return db

    # ---- what the web pages read and write ----

    def settings(self, project):
        with closing(self._db()) as db:
            row = db.execute("SELECT * FROM autopilot_settings WHERE project=?", (project,)).fetchone()
        return row or {"project": project, "enabled": 0, "max_sessions": 2, "owner": None, "branch": WORK_BRANCH,
                       "plan": ""}

    def _limit(self, project, key):
        """One setting of the project that the owner changes on the Settings page (settings.py)."""
        with closing(self._db()) as db:
            return limits.get(db, project, key)

    def target(self, project):
        """Where the project's agents build: (the repository as GitHub names it, such as example/project; the work
        branch that each pull request goes to). The repository is "" for a project that is not registered."""
        with closing(self._db()) as db:
            registered = _table(db, "wf_projects") and db.execute(
                "SELECT repos FROM wf_projects WHERE project=?", (project,)).fetchone()
        # shortcut: the agents build in the project's first repository; a project with two needs a setting for it.
        repository = json.loads(registered["repos"])[0] if registered else ""
        return repository, self.settings(project)["branch"]

    def add_ci_item(self, project, owner, key, host):
        """Add the work item "Add automatic checks (CI)" when the repository has no automatic check and the setting
        `ci_setup` is on. The item has a fixed origin, so the project gets it one time only: an item that the owner
        declined does not come back. Returns the item, or None when the board added none."""
        repository, branch = self.target(project)
        if not repository or not self._limit(project, "ci_setup"):
            return None
        try:
            forge = host.check(repository, branch)["forge"]
        except (HostError, ValueError, KeyError):
            return None  # the set-up page shows what the machine lacks
        if forge["ci"] or not forge["repository"]:
            return None
        return self.ledger.capture(project, owner, key, CI_ITEM_TITLE, detail=CI_ITEM_TEXT, origin=CI_ITEM_ORIGIN)

    def save_settings(self, project, owner, key, enabled, max_sessions, branch=None, plan=None):
        """The owner turns autopilot on or off; whoever saves it receives the agents' actions. With no `branch`,
        the work branch stays as it is. `plan` is the text of the plan's stages (direction.stages); with None, the
        plan stays as it is."""
        if type(max_sessions) is not int or not 1 <= max_sessions <= MAX_SESSIONS_LIMIT:
            raise ValueError(f"Choose 1 to {MAX_SESSIONS_LIMIT} sessions")
        branch = branch or self.settings(project)["branch"]
        # The name goes into a command on the agent container, so only the characters of a usual branch name pass.
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]{0,99}", branch):
            raise ValueError("Give the work branch a name of letters, digits, dots, hyphens, underscores and slashes")
        plan = self.settings(project)["plan"] if plan is None else plan
        if len(plan) > 4000:
            raise ValueError("Write the plan in 4,000 characters or fewer")

        def apply(conn, now):
            conn.execute("INSERT INTO autopilot_settings(project,enabled,max_sessions,owner,updated_at,branch,plan) "
                         "VALUES (?,?,?,?,?,?,?) ON CONFLICT(project) DO UPDATE SET "
                         "enabled=excluded.enabled,max_sessions=excluded.max_sessions,owner=excluded.owner,"
                         "updated_at=excluded.updated_at,branch=excluded.branch,plan=excluded.plan",
                         (project, int(bool(enabled)), max_sessions, owner, now, branch, plan))
            return None, {}

        self.ledger._command(project, owner, key, "autopilot_settings",
                             dict(enabled=bool(enabled), max_sessions=max_sessions, branch=branch, plan=plan), apply)
        if not enabled:
            self._close_alert(f"no-start/{project}")  # with the autopilot off, no agent must start

    def models(self):
        """The settings of the model choice, and what the board chose for each tool (model_choice.py)."""
        with closing(self._db()) as db:
            return dict(model_choice.choices(db), settings=model_choice.settings(db))

    def save_model_key(self, project, owner, key, api_key):
        """The owner saves the key of Artificial Analysis, or removes it with "". The record of the command tells
        only that a key was saved, never the key."""
        if not re.fullmatch(r"[A-Za-z0-9_-]{0,200}", api_key):
            raise ValueError("A key has only letters, digits, hyphens and underscores")

        def apply(conn, now):
            model_choice.save_key(conn, api_key)
            return None, {}

        self.ledger._command(project, owner, key, "model_key", dict(key="saved" if api_key else "removed"), apply)
        self._close_alert(MODELS_NOT_READ)  # the next run of the timer reads with the new key

    def save_model_scores(self, project, owner, key, lowest, highest_cost):
        """The owner saves the two lines of each kind of work: its lowest score, in percent of the best score, and
        its highest cost."""
        kinds = set(model_choice.KINDS)
        if set(lowest) != kinds or not all(type(v) is int and 1 <= v <= 100 for v in lowest.values()):
            raise ValueError("Give each lowest score as a number from 1 to 100")
        if set(highest_cost) != kinds or not all(type(v) is int and 1 <= v <= 1_000_000 for v in highest_cost.values()):
            raise ValueError("Give each highest cost as a number from 1 to 1000000")

        def apply(conn, now):
            for kind in model_choice.KINDS:
                model_choice.save_setting(conn, kind, lowest[kind])
                model_choice.save_setting(conn, f"{kind}_cost", highest_cost[kind])
            return None, {}

        self.ledger._command(project, owner, key, "model_scores", dict(lowest=lowest, highest_cost=highest_cost), apply)

    def save_own_models(self, project, owner, key, own):
        """The owner chooses the tool, the model and the effort of each kind of work by hand. `own` is {kind of
        work: "tool model effort"}; "" gives the choice of that kind back to the board."""
        reported = {" ".join(entry) for entry in self.models()["reported"]}
        if set(own) != set(model_choice.KINDS) or not all(value == "" or value in reported for value in own.values()):
            raise ValueError("Choose a model that a tool of this machine reports")

        def apply(conn, now):
            for kind, value in own.items():
                model_choice.save_own_choice(conn, kind, *(value.split(" ") if value else ()))
            return None, {}

        self.ledger._command(project, owner, key, "model_own", dict(own=own), apply)

    def sessions(self, project, work_id=None):
        """Every session of one item, its open ones first (the item page shows the first), then newest first;
        or the project's open sessions, newest first, each with its item's merged pull request links."""
        with closing(self._db()) as db:
            if work_id is not None:
                return db.execute(f"SELECT *,{REPLY_WAITS} FROM agent_sessions WHERE project=? AND work_id=? "
                                  f"ORDER BY state IN {OPEN_STATES} DESC, id DESC", (project, work_id)).fetchall()
            sessions = db.execute(f"SELECT *,{REPLY_WAITS} FROM agent_sessions WHERE project=? AND state IN {OPEN_STATES} "
                                  "ORDER BY id DESC", (project,)).fetchall()
            # The agent panel links each item's merged pull requests: _follow_merge records "Merged as <url>. ..."
            items = sorted({s["work_id"] for s in sessions})
            merged = {}
            for event in db.execute(f"SELECT work_id, json_extract(payload,'$.reason') AS reason FROM events "
                                    f"WHERE project=? AND work_id IN ({','.join('?' * len(items))}) AND actor=? "
                                    "AND json_extract(payload,'$.reason') LIKE 'Merged as https://%' ORDER BY id",
                                    (project, *items, ACTOR)):
                merged.setdefault(event["work_id"], []).append(event["reason"].split()[2].rstrip("."))
            return [s | {"merged": merged.get(s["work_id"], [])} for s in sessions]

    def reports(self, project, limit=3):
        """The project's newest finished reports, newest first: the floor's "Where things stand" shows them."""
        with closing(self._db()) as db:
            return db.execute("SELECT * FROM agent_sessions WHERE project=? AND report_status='done' "
                              "ORDER BY report_at DESC LIMIT ?", (project, limit)).fetchall()

    def runs_by_tool(self, project, since):
        """(tool, agent runs) of the runs that started at or after the ISO time `since`, the most runs first."""
        with closing(self._db()) as db:
            return [(r["tool"], r["runs"]) for r in db.execute(
                "SELECT tool, count(*) AS runs FROM agent_sessions WHERE project=? AND started_at>=? "
                "GROUP BY tool ORDER BY runs DESC, tool", (project, since))]

    def merges(self, project, limit=3):
        """The project's newest merged pull requests, newest first, as _follow_merge records them: "Merged as <url>. ...".
        The floor's "Where things stand" shows them, because a merge is the outcome that matters most."""
        with closing(self._db()) as db:
            return [dict(work_id=r["work_id"], at=r["created_at"], url=r["reason"].split()[2].rstrip("."))
                    for r in db.execute("SELECT work_id, created_at, json_extract(payload,'$.reason') AS reason FROM events "
                                        "WHERE project=? AND actor=? AND json_extract(payload,'$.reason') LIKE 'Merged as https://%' "
                                        "ORDER BY id DESC LIMIT ?", (project, ACTOR, limit))]

    def first_starts(self, project):
        """When the first agent session of each item started: {work ID: time stamp}. The roadmap shows it as the
        actual start of the work."""
        with closing(self._db()) as db:
            rows = db.execute("SELECT work_id, MIN(started_at) AS first FROM agent_sessions WHERE project=? GROUP BY work_id",
                              (project,))
            return {r["work_id"]: r["first"] for r in rows}

    def requests(self, session_id):
        with closing(self._db()) as db:
            return db.execute("SELECT * FROM agent_requests WHERE session_id=? ORDER BY id DESC", (session_id,)).fetchall()

    def ask(self, project, work_id, actor, key, kind, body=""):
        """Record the owner's reply, stop or accept for the item's open session; the next tick delivers it."""
        _refuse_agent(actor)
        session = next((s for s in self.sessions(project, work_id) if s["state"] in OPEN_STATES), None)
        if session is None:
            raise ValueError("This item has no open agent session")
        if kind not in ("reply", "stop", "accept"):
            raise ValueError("Unknown request")
        if kind == "reply" and not body.strip():
            raise ValueError("Write a reply")
        if kind == "accept" and (session["purpose"], session["state"]) != ("build", "finished"):
            raise ValueError("Only a finished build can be accepted")

        def apply(conn, now):
            conn.execute("INSERT INTO agent_requests(session_id,kind,body,actor,created_at) VALUES (?,?,?,?,?)",
                         (session["id"], kind, body[:16384], actor, now))
            # Answering is the owner's whole part, so the action ends now; a failed delivery opens a new one.
            self._finish_actions(conn, project, work_id, f"{actor} answered ({kind}); the autopilot delivers it", now)
            return work_id, {}

        self.ledger._command(project, actor, key, "agent_request", dict(id=work_id, kind=kind, body=body[:16384]), apply)

    def decide(self, project, work_id, action_id, actor, key, work_version, action_version, approve, note=""):
        """The owner approves or declines a proposal; the decision closes its action.

        Approve moves an improvement to New requests, where the agents plan it. Approve of another size of a
        department changes the sizes and the item is done. Decline declines the item. The versions come from the page,
        so a replayed form returns the recorded result and a stale one is refused.

        `note` is a change that the owner wants with Approve, or the reason of Decline. It becomes a message on the item:
        the item page shows it, and the agent that plans an approved improvement reads it (see plan_prompt)."""
        _refuse_agent(actor)
        work = self.ledger.get_work(project, work_id)
        size_request = work["title"].startswith(SIZE_REQUEST)
        if not size_request and not work["title"].startswith("Improvement: "):
            raise LedgerConflict(f"GF-{work_id} is not a proposal")
        verb = "approved" if approve else "declined"
        with closing(self._db()) as db:
            # Check the action before the item moves, so a refused decision changes nothing. A form that is sent again
            # has its move on record: it replays below.
            if not db.execute("SELECT 1 FROM commands WHERE project=? AND key=?", (project, f"{key}/move")).fetchone():
                self._check_action(db, project, work_id, action_id, action_version, actor)
        if approve and size_request:
            self._finish_size_request(project, work_id, work_version, actor, f"{key}/move")
        else:
            self.ledger.transition(project, actor, f"{key}/move", work_id, work_version,
                                   "needs_triage" if approve else "declined", reason=f"{actor} {verb} the proposal")
        if note.strip():
            self.ledger.post_message(project, actor, f"{key}/note", work_id, note.strip()[:16000])
        self._close_by(project, work_id, action_id, action_version, actor, f"{key}/close", verb)
        if approve and size_request:
            self._approve_size(project, work_id, actor, key)

    def set_size(self, project, actor, key, role, size):
        """The owner sets the size of a department by hand, or approves a request for it. This is the approved size
        and the size now. The new size applies to the next start of an agent run, so the factory does not stop."""
        Workflow(self.ledger).set_capacity(project, actor, key, role, size)
        # The note of an earlier change by the factory does not describe this size, so it goes.
        self._save_size(project, role, approved=size, short_since=None, idle_since=None, note="", noted_at="")

    def _finish_size_request(self, project, work_id, version, actor, key):
        """The item of an approved request is done: no agent plans or builds it."""
        def apply(conn, now):
            work = _row(conn, "work", project, work_id)
            if work["state"] != "discovery" or work["version"] != version:
                raise LedgerConflict("This item changed. Reload the page")
            conn.execute("UPDATE work SET state='done',updated_at=?,version=version+1 WHERE project=? AND id=?",
                         (now, project, work_id))
            return work_id, {"state": "done"}

        self.ledger._command(project, actor, key, "autopilot_state",
                             dict(id=work_id, before="discovery", after="done", reason=f"{actor} approved the size"), apply)

    def _approve_size(self, project, work_id, actor, key):
        with closing(self._db()) as db:
            row = db.execute("SELECT * FROM department_sizes WHERE project=? AND request=?", (project, work_id)).fetchone()
        if row is None:
            return  # a form that was sent twice: the first one changed the sizes
        settings = self.settings(project)
        if row["ask_total"] and row["ask_total"] > settings["max_sessions"]:
            self.save_settings(project, actor, f"{key}/total", settings["enabled"], row["ask_total"])
        department = next(d for d in self.departments(project) if d["role"] == row["role"])
        size, approved = department["slots"] or 0, department["approved"] or 0
        # The owner can change the size by hand while a request is open, so the title tells which kind this one is.
        if self.ledger.get_work(project, work_id)["title"].startswith(SIZE_REQUEST + "remove"):
            if row["ask_size"] < size:
                # The approved size stays, so the factory adds the agent again by itself when work waits.
                name = DEPARTMENT_NAMES[row["role"]]
                self._change_size(project, row["role"], row["ask_size"], approved,
                                  f"The factory lowered {name} from {size} to {row['ask_size']} agents: no work waited.")
        elif row["ask_size"] and row["ask_size"] > approved:
            self.set_size(project, actor, f"{key}/size", row["role"], row["ask_size"])
        self._save_size(project, row["role"], request=None, ask_size=None, ask_total=None, short_since=None)

    def close(self, project, work_id, action_id, actor, key, version):
        """The owner marks an agent action done after reading it. A proposal needs Approve or Decline instead."""
        _refuse_agent(actor)
        if is_proposal(self.ledger.get_work(project, work_id)):
            raise LedgerConflict("Approve or decline this improvement proposal")
        waiting = next((s for s in self.sessions(project, work_id) if s["state"] == "needs_you"
                        or s["state"] == "finished" and s["reason"] in OWNER_DECIDES), None)
        self._close_by(project, work_id, action_id, version, actor, key, "marked it done", tell=waiting)

    @staticmethod
    def _check_action(conn, project, work_id, action_id, version, actor):
        """Refuse unless this is the open agent action of the item, at the version of the page, and the actor owns it."""
        action = _row(conn, "actions", project, action_id)
        if action["kind"] != "agent" or action["work_id"] != work_id:
            raise LedgerConflict("This is not an agent action of this item")
        if action["state"] != "open" or action["version"] != version:
            raise LedgerConflict("This action is closed or changed. Reload the page")
        if action["owner"] != actor:
            raise LedgerConflict("Only the action's owner can close it")
        return action

    def _close_by(self, project, work_id, action_id, version, actor, key, verb, tell=None):
        """Close the action. `tell` is a session that goes on only after the owner's word: it gets a reply that says
        that the owner wrote none. A session that waits asked the question itself. For a finished one the board asked,
        so the reply carries the board's request."""
        def apply(conn, now):
            action = self._check_action(conn, project, work_id, action_id, version, actor)
            self._finish_actions(conn, project, work_id, f"{actor} {verb}", now)
            if tell is not None:
                body = NO_ANSWER if tell["state"] == "needs_you" else BOARD_ASKED.format(request=action["body"])
                conn.execute("INSERT INTO agent_requests(session_id,kind,body,actor,created_at) VALUES (?,'reply',?,?,?)",
                             (tell["id"], body, actor, now))
            return work_id, {}

        self.ledger._command(project, actor, key, "agent_action_done", dict(id=work_id, action=action_id, version=version), apply)

    def usage(self):
        """The usage ceiling and warning, in percent, and each tool's latest reading of each usage window. A reading
        counts until its window resets. After that the tool's use is unknown and holds nothing: only a session of
        that tool reads it again, so holding the tool until then would hold it for good."""
        now = time.time()
        with closing(self._db()) as db:
            ceiling, warning = usage_ceiling(db), usage_warning(db)
            readings = db.execute("SELECT * FROM agent_usage ORDER BY tool,window_minutes").fetchall()
        for r in readings:
            r["current"] = r["resets_at"] > now
            r["limited"] = r["current"] and r["used_percent"] >= OWN_CEILING.get(r["tool"], ceiling)
            r["warning"] = r["current"] and not r["limited"] and r["used_percent"] >= warning
        return dict(ceiling=ceiling, warning=warning, readings=readings)

    def limited(self):
        """The tools at the usage ceiling now."""
        return {r["tool"] for r in self.usage()["readings"] if r["limited"]}

    def tools(self):
        """The agent host's latest report of each tool, with `usable`: the tool is installed, it is not signed
        out, and it has the report plugin. Without the plugin a session cannot report, and the board takes its work
        as silent. An agent host with an older session script gives no report, and each tool then counts as usable.
        `tried` and `result` tell the last update that the board started; None when there was none."""
        with closing(self._db()) as db:
            rows = db.execute("SELECT t.*, u.tried, u.result FROM agent_tools t LEFT JOIN agent_tool_updates u ON u.tool=t.tool "
                              "AND u.tried=(SELECT max(tried) FROM agent_tool_updates WHERE tool=t.tool) ORDER BY t.tool").fetchall()
        return [dict(r, usable=bool(r["installed"]) and r["signed_in"] != 0 and r["plugin"] != 0) for r in rows]

    def tool_titles(self):
        """The name of each tool for people, as its harness tells it in the agent host's report. Before the first
        report, and with an older session script, it is the name of the tool with a capital letter."""
        reported = {t["tool"]: t["title"] for t in self.tools() if t["title"]}
        return {tool: tool.capitalize() for tool in TOOLS} | reported

    def tokens(self, since):
        """The tokens that each tool used on each UTC day from the ISO day `since`, the oldest day first: rows of
        tool, day, tokens and observed, the time of the count."""
        with closing(self._db()) as db:
            return db.execute("SELECT * FROM agent_tokens WHERE day>=? ORDER BY day,tool", (since,)).fetchall()

    def alerts(self):
        """The alerts of the factory itself, the open ones first (factory_alerts.py)."""
        with closing(self._db()) as db:
            return factory_alerts.newest(db)

    def factory_rows(self, project):
        """The rows that factory_measures reads: the requests of the project, their state changes, the agent sessions,
        the agents' requests to the owner, the factory alerts and the tokens of each day."""
        with closing(self._db()) as db:
            db.execute("PRAGMA query_only=ON")
            # A size request of a department is the owner's decision, not work that the factory delivers.
            items = db.execute("SELECT id,state,created_at FROM work WHERE project=? AND kind='request' AND title NOT LIKE ?",
                               (project, SIZE_REQUEST + "%")).fetchall()
            # The board and the autopilot change a state with two commands: "transition" and "autopilot_state".
            moves = db.execute(
                "SELECT e.work_id,coalesce(json_extract(e.payload,'$.state'),json_extract(e.payload,'$.after')) AS after,"
                "coalesce(json_extract(e.payload,'$.reason'),'') AS reason,e.created_at AS at FROM events e "
                "JOIN work w ON w.project=e.project AND w.id=e.work_id "
                "WHERE e.project=? AND w.kind='request' AND w.title NOT LIKE ? "
                "AND e.command IN ('transition','autopilot_state') ORDER BY e.id", (project, SIZE_REQUEST + "%")).fetchall()
            sessions = db.execute("SELECT work_id,purpose,state,reason,started_at,updated_at FROM agent_sessions "
                                  "WHERE project=? ORDER BY id", (project,)).fetchall()
            requests = db.execute("SELECT work_id,state,created_at FROM actions WHERE project=? AND kind='agent'",
                                  (project,)).fetchall()
        tokens = defaultdict(int)
        for row in self.tokens(""):  # every day: the result of an improvement needs the days before its change
            tokens[row["day"]] += row["tokens"]
        return {"items": items, "moves": moves, "sessions": sessions, "requests": requests, "alerts": self.alerts(),
                "tokens": [{"day": day, "tokens": n} for day, n in sorted(tokens.items())]}

    def qa_summary(self):
        """The newest daily summary of the factory QA lead, or None."""
        with closing(self._db()) as db:
            return db.execute("SELECT day,text,at FROM qa_summaries ORDER BY day DESC LIMIT 1").fetchone()

    def qa_work(self):
        """What the factory QA lead works on (factory_qa.py, table qa_work) by key, the keys of the conditions that the
        board told the lead, and the time of the lead's last screen change (0 while it does not run)."""
        with closing(self._db()) as db:
            work = {r["key"]: r for r in db.execute("SELECT key,text,at FROM qa_work")}
            lead = db.execute("SELECT told,active_at FROM qa_lead").fetchone()
        return work, set(json.loads(lead["told"])) if lead else set(), lead["active_at"] if lead else 0

    def qa_waits(self):
        """The newest records of the waits that the factory QA lead checked, and what it did (factory_qa.py)."""
        with closing(self._db()) as db:
            return db.execute("SELECT at,work_id,wait,action FROM qa_waits ORDER BY at DESC, rowid LIMIT 10").fetchall()

    def _open_alert(self, key, text):
        with closing(self._db()) as db, db:
            factory_alerts.open_alert(db, key, text)

    def _close_alert(self, key):
        with closing(self._db()) as db, db:
            factory_alerts.close_alert(db, key)

    def _held(self):
        """The tools that did not work in the last HOLD_SECONDS: see _hold_tool."""
        newest = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - HOLD_SECONDS))
        return {a["key"].removeprefix("tool/") for a in self.alerts()
                if a["key"].startswith("tool/") and a["closed_at"] is None and a["opened_at"] > newest}

    def _hold_tool(self, tool, why):
        """The tool did not work: hold it, and tell the owner one time. A hold that is older than HOLD_SECONDS ended,
        so its alert closes and a new one opens: the owner gets one message for each day that the tool does not work."""
        if tool in self._held():
            return
        self._close_alert(f"tool/{tool}")
        self._open_alert(f"tool/{tool}", f"{tool.capitalize()} did not work: {why}. The board gives its work to the other "
                                         "tools and tries this tool again each day. When the tool is signed out, sign in "
                                         "on the computer where the agents run. This alert closes by itself when a "
                                         "session of this tool reports.")

    def _unusable(self):
        return {t["tool"] for t in self.tools() if not t["usable"]}

    def _kind(self, project, purpose, work_id):
        """The kind of work of a session, as model_choice.KINDS names it. A build has the size that the plan of its
        item told. An item whose plan told no size has a build of normal size."""
        if purpose != "build":
            return purpose
        with closing(self._db()) as db:
            row = db.execute("SELECT size FROM build_sizes WHERE project=? AND work_id=?", (project, work_id)).fetchone()
        return model_choice.SIZES[row["size"] if row else "normal"]

    def _barred(self, kind):
        """The tools that get no work of this kind: no model of theirs reaches its lowest score (model_choice.py), or
        the usual model of the tool does not do this kind of work (USUAL_WORK). No tool is barred when these rules
        leave no usable tool for the work."""
        models = self.models()
        chosen = models["chosen"]
        by_score = {tool for tool, kinds in chosen.items() if kinds[kind] is None}
        by_usual_model = {tool for tool, kinds in USUAL_WORK.items() if tool not in chosen and kind not in kinds}
        # The owner's own choice of a tool for this kind of work comes before both rules.
        barred = (by_score | by_usual_model) - {models["own"].get(kind, {}).get("tool")}
        # The factory uses what the machine has. When no usable tool may do this kind of work, each usable tool
        # may do it: the work must not wait for a tool that is not installed (2026-12-08, a machine with only OpenCode).
        if not set(TOOLS) - self._unusable() - barred:
            return set()
        return barred

    def _model(self, tool, kind):
        """The (model, effort) for a session of this tool and kind of work: the owner's own choice, or else what the
        board chose. (None, None) when there is none: the tool then runs its usual model."""
        models = self.models()
        own = models["own"].get(kind)
        if own and own["tool"] == tool:
            return own["model"], own["effort"] or None
        entry = models["chosen"].get(tool, {}).get(kind)
        return (entry["model"], entry["effort"]) if entry else (None, None)

    def _used_percent(self):
        """Of each tool, the largest used part of a current usage window, in percent."""
        used = {}
        for reading in self.usage()["readings"]:
            if reading["current"]:
                used[reading["tool"]] = max(used.get(reading["tool"], 0), reading["used_percent"])
        return used

    def _pick_tool(self, project, limited, kind, other_than=None):
        """The usable tool below the ceiling, other than `other_than`, that may do this kind of work; None when there
        is none. Of these, the tool that used the smallest part of its plan: each tool has its own plan with a monthly
        price, so the plan with the most room does the most work. A tool with no reading of its
        plan counts as not used. Then the tool with the fewest open sessions. A tool whose model for this work costs
        more than the highest cost of the work comes after the others. A tool with a stalled session, or one that is
        held, is the last choice: whatever stopped it, a lost sign-in say, can stop each new session of that tool
        too."""
        sessions = self.sessions(project)
        open_tools = [s["tool"] for s in sessions if s["state"] in ("working", "needs_you")]
        stalled = {s["tool"] for s in sessions if s["reason"] == STALLED} | self._held()
        free = [t for t in TOOLS if t not in limited | self._unusable() | self._barred(kind) and t != other_than]
        models = self.models()
        # The tool that the owner chose for this kind of work gets it when it is free.
        own = models["own"].get(kind, {}).get("tool")
        if own in free:
            return own
        chosen, highest_cost = models["chosen"], models["settings"]["highest_cost"][kind]
        # A tool that works only because no other tool is usable can have no chosen model: it runs its usual model.
        costly = {tool for tool in free if tool in chosen and chosen[tool][kind] and chosen[tool][kind]["cost"] > highest_cost}
        used = self._used_percent()
        return min(free, key=lambda tool: (tool in stalled, tool in costly, used.get(tool, 0), open_tools.count(tool)),
                   default=None)

    def departments(self, project):
        """The autopilot's departments. For each: the items it holds now, counting the autopilot's sessions and
        enrolled agents' work together; the items waiting for it in the autopilot's queue; its size now (`slots`,
        None when it has no size of its own: only the total limits it then); its approved size; the item of its
        open request for a larger size; and the last change of its size that the autopilot made."""
        waiting = [DEPARTMENTS[purpose] for purpose, _ in self.queue(project)]
        proposed = {w["id"] for w in self.ledger.list_work(project) if is_proposal(w)}
        with closing(self.ledger._connect()) as db:
            slots = {}
            if _table(db, "dispatch_roles"):  # the Workflow creates it
                slots = dict(db.execute("SELECT role,slots FROM dispatch_roles WHERE project=?", (project,)).fetchall())
            rows = {r["role"]: dict(r) for r in db.execute("SELECT * FROM department_sizes WHERE project=?", (project,))}
            departments = []
            for role in DEPARTMENTS.values():
                row, size = rows.get(role, {}), slots.get(role)
                departments.append(dict(
                    role=role, holds=len(_load(db, project, role)), waiting=waiting.count(role), slots=size,
                    # A size that is above the recorded approval was set outside the board, by the operator: it counts.
                    approved=None if size is None else max(size, row.get("approved") or 0),
                    request=row.get("request") if row.get("request") in proposed else None,
                    note=row.get("note", ""), noted_at=row.get("noted_at", "")))
            return departments

    # ---- the timer ----

    def tick(self):
        self._prs = {}
        host_now, live = self.host.list()
        self._stop_ended_sessions(live)
        try:
            self._record_usage(self.host.usage())
        except (HostError, ValueError) as exc:
            print(f"usage not read: {exc}")  # the last readings still count until their windows reset
        self._read_tools_and_tokens()
        with closing(self._db()) as db:
            projects = [r["project"] for r in db.execute(
                f"SELECT project FROM autopilot_settings WHERE enabled=1 UNION "
                f"SELECT project FROM agent_sessions WHERE state IN {OPEN_STATES}")]
        if any(self.settings(project)["enabled"] for project in projects):  # with the autopilot off, the tools stay as they are
            self._update_one_tool(live)
        for project in projects:
            try:
                self._tick_project(project, live, host_now)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                # The web server held the database for longer than the wait. Each step starts from the recorded
                # state, so the next minute goes on from here.
                print(f"{project}: the database was busy, so the rest of this minute is skipped")
        if self.qa_lead:
            try:
                factory_qa.tick(self, live, host_now)
            except sqlite3.OperationalError as exc:
                if "locked" not in str(exc):
                    raise
                print(f"{factory_qa.NAME}: the database was busy, so the lead's step is skipped this minute")
        self._read_model_scores()  # last, so that a slow answer does not hold the work of this minute

    def _read_tools_and_tokens(self):
        """Read the tools report and the token counts of the host, at most once in TOOLS_SECONDS."""
        # Each run of the timer is a new process, so the time of the last report comes from the database.
        with closing(self._db()) as db:
            last = db.execute("SELECT max(observed) AS at FROM agent_tools").fetchone()["at"]
        if last is not None and time.time() - last < TOOLS_SECONDS:
            return
        try:
            self._record_tools(self.host.tools())
        except (HostError, ValueError) as exc:
            print(f"tools not read: {exc}")  # the last report still counts
        try:
            self._record_tokens(self.host.tokens())
        except (HostError, ValueError) as exc:
            print(f"tokens not read: {exc}")  # the last counts stay

    def _tick_project(self, project, live, host_now):
        settings = self.settings(project)
        if settings["enabled"]:
            # Each approved build must reach a merge, so an approved build that is closed goes back to the publish.
            with closing(self._db()) as db, db:
                db.execute("UPDATE agent_sessions SET state='finished',reason=? WHERE project=? AND purpose='build' "
                           "AND state='closed' AND reason='Approved by the review'", (NOT_PUBLISHED, project))
        # Following first frees the slots of sessions that just finished, so the owner's replies get them
        # before new sessions start.
        self._follow_sessions(project, live, host_now)
        self._deliver_requests(project, live)
        self._wake_waiting(project, live, host_now)
        self._retry_stalled(project, host_now)
        if settings["enabled"]:
            self._track_pull_requests(project)
            self._close_ended_alerts(project)
            self._bring_back(project, datetime.now(timezone.utc).date())
            self._start_sessions(project, host_now)
            self._size_departments(project, host_now)
            self.plan_roadmap(project, datetime.now(timezone.utc).date())
            self._undo_worse_improvements(project)

    def _close_ended_alerts(self, project):
        """Close each alert of an item when its fault is gone, so an open alert is a fault that still exists.
        "The goal is not reached" closes when the item is done after a later merge, or closed. A new plan or an
        item set aside does not close it, because the goal is still not reached then. "The request is not clear" closes when no
        session of the item is in that loop."""
        goal, not_clear = f"goal-not-reached/{project}/", f"not-clear/{project}/"
        for alert in self.alerts():
            key = alert["key"]
            if alert["closed_at"] is not None:
                continue
            if key.startswith(goal):
                if self.ledger.get_work(project, int(key.removeprefix(goal)))["state"] in ("done", "declined", "duplicate"):
                    self._close_alert(key)
            elif key.startswith(not_clear):
                sessions = self.sessions(project, int(key.removeprefix(not_clear)))
                if not any(s["reason"] in (NOT_CLEAR, NOT_CLEAR_AGAIN) for s in sessions):
                    self._close_alert(key)

    def _bring_back(self, project, today):
        """Send set-aside items back to New requests, where the agents plan them again: each deferred item on its date,
        and the old items that have no next step (parked, or deferred with no date) RETURN_EACH at a time.

        An old item that groups other items ("Part of #<its issue>" or "Part of GF-<it>" in their text) waits for
        its open parts instead of a plan, so the work of the parts is not done twice."""
        until = self.ledger.deferred_until(project)
        work = self.ledger.list_work(project)
        for w in work:
            if w["state"] == "deferred" and until.get(w["id"]) and until[w["id"]] <= today.isoformat():
                self.ledger.transition(project, ACTOR, f"autopilot/back/{w['id']}/{w['version']}", w["id"],
                                       w["version"], "needs_triage", reason=f"The date of the deferral came: {until[w['id']]}")
        old = [w for w in sorted(work, key=lambda w: w["id"]) if w["kind"] == "request"
               and (w["state"] == "parked" or w["state"] == "deferred" and not until.get(w["id"]))]
        if not old:
            return
        if any(purpose == "plan" for purpose, _ in self.queue(project)):
            return  # the plans of the items that wait now come first
        for w in old[:RETURN_EACH]:
            issue = re.search(r"github\.com/[\w.-]+/[\w.-]+/issues/(\d+)", w["detail"].split("\n", 1)[0])
            part = re.compile(rf"\bPart of (GF-{w['id']}{f'|#{issue[1]}' if issue else ''})\b")
            parts = [p["id"] for p in work if p["id"] != w["id"] and p["state"] in UNFINISHED and part.search(p["detail"])]
            waits = self._add_blockers(project, w["id"], parts)
            reason = next((e["payload"].get("reason") for e in reversed(self.ledger.events(project, w["id"]))
                           if e["command"] == "transition"), None)
            key = f"autopilot/back/{w['id']}/{w['version']}"
            if not waits:
                self.ledger.post_message(project, ACTOR, f"{key}/message", w["id"],
                                         RETURNED_MESSAGE.format(state=w["state"], reason=reason or "none"))
            self.ledger.transition(project, ACTOR, key, w["id"], w["version"], "needs_triage", reason=GROUP_WAITS.format(
                items=", ".join(f"GF-{n}" for n in waits)) if waits else RETURNED)

    def _undo_worse_improvements(self, project):
        """For each delivered improvement whose result is Worse (factory_measures.verdict), capture one item that undoes
        it, and keep an alert open until that item is closed. The command key holds each improvement to one item."""
        from gemba.measures import factory_measures
        work = self.ledger.list_work(project)
        if not any(improvement.is_improvement(w) for w in work):
            return  # the rows of the measures take time to read
        titles = {w["id"]: w["title"].removeprefix("Improvement: ") for w in work}
        verdicts = factory_measures.verdicts(work, self.factory_rows(project), datetime.now(timezone.utc))
        for work_id, verdict in verdicts.items():
            if verdict["result"] != "Worse":
                continue
            key = f"improvement-undo/{work_id}"
            with closing(self._db()) as db:
                captured = db.execute("SELECT response FROM commands WHERE project=? AND key=?", (project, key)).fetchone()
            # An existing item is read back, so that a later change of the title or the owner cannot refuse the key.
            undo = json.loads(captured["response"]) if captured else self.ledger.capture(
                project, ACTOR, key, f"Undo: {titles[work_id]}"[:500], source="Improvement result",
                owner=self.settings(project)["owner"] or ACTOR,
                detail=f"The result of the improvement GF-{work_id} is Worse: after its change, its measure or the lead "
                       f"time went above the normal range from before the change. The Improvements page shows the "
                       f"charts. Undo the change of GF-{work_id}.")
            alert = f"improvement-worse:{project}:{work_id}"
            if self.ledger.get_work(project, undo["id"])["state"] in ("done", "declined", "duplicate"):
                self._close_alert(alert)
            else:
                self._open_alert(alert, f"{project}: the improvement GF-{work_id} made the factory worse. "
                                        f"GF-{undo['id']} undoes its change.")

    def _track_pull_requests(self, project):
        """Give each open pull request that the board did not publish a review item. The item's origin is the pull
        request's address at its head commit (.../pull/N/commits/<sha>). So the agents review each commit that a
        contributor pushes once, and a pull request that is under review now gets no second item."""
        try:
            pull_requests = self.host.open_prs(self.target(project)[0])
        except (HostError, ValueError) as exc:
            print(f"{project}: pull requests not read: {exc}")
            return
        origins = {w["origin"]: w["state"] for w in self.ledger.list_work(project) if w["origin"]}
        published = set(pull_requests["published"])
        self._decline_closed_reviews(project, pull_requests["open"])
        for pr in pull_requests["open"]:
            branch, origin = pr["headRefName"], f"{pr['url']}/commits/{pr['headRefOid']}"
            if branch in published or branch.startswith(CANARY) or origin in origins:
                continue
            earlier = [state for o, state in origins.items() if o.startswith(pr["url"] + "/")]
            if any(state != "done" for state in earlier):
                continue  # its review runs now; the next tick after it is done sees the new commits
            self._capture_pr_review(project, pr, origin, reviewed_before=bool(earlier))

    def _capture_pr_review(self, project, pr, origin, reviewed_before):
        """Capture a review item for a pull request that the board did not publish."""
        author = (pr.get("author") or {}).get("login", "someone")
        again = " It was reviewed before: read that review and check the new commits against it." if reviewed_before else ""
        self.ledger.capture(
            project, ACTOR, f"autopilot/pr-review/{public_id(origin)}",
            f"Review PR #{pr['number']}: {pr['title']}"[:500], source="Open pull request", origin=origin,
            owner=self.settings(project)["owner"] or ACTOR,
            detail=f"{pr['url']} by {author} is open, and the board did not publish it.{again} Review it as "
                   "the repository's maintainer (\"Maintainer work\" in your instructions). Plan: recommend ready, so that "
                   "the build session reviews it; the review decides to approve, ask for changes or close it.")

    def _decline_closed_reviews(self, project, open_prs):
        """Decline each review item whose pull request merged or closed before the item was planned."""
        # gemba-session open-prs reads at most 200 pull requests: a full list may leave out open ones.
        if len(open_prs) >= 200:
            return
        still_open = {pr["url"] for pr in open_prs}
        for w in self.ledger.list_work(project):
            if (w["state"] == "needs_triage" and PULL_REQUEST.fullmatch(w["origin"] or "")
                    and w["origin"].rsplit("/commits/", 1)[0] not in still_open):
                self.ledger.transition(project, ACTOR, f"autopilot/pr-closed/{w['id']}", w["id"], w["version"],
                                       "declined", reason="The pull request is no longer open, so it needs no review.")

    def _deliver_requests(self, project, live):
        with closing(self._db()) as db:
            pending = db.execute("SELECT r.*,s.name,s.purpose,s.work_id "
                                 "FROM agent_requests r "
                                 "JOIN agent_sessions s ON s.id=r.session_id WHERE s.project=? AND r.done_at IS NULL ORDER BY r.id",
                                 (project,)).fetchall()
        for r in pending:
            with closing(self._db()) as db:
                # An earlier request of this tick can have stopped the session or given it to another tool.
                session = db.execute("SELECT * FROM agent_sessions WHERE id=?", (r["session_id"],)).fetchone()
            try:
                result = self._deliver(project, r, session, live)
            except (HostError, LedgerConflict) as exc:
                result = f"Not delivered: {exc}"
                self._open_action(project, r["work_id"], f"GF-{r['work_id']}: Your {r['kind']} was not delivered "
                                                         f"({headline(str(exc))}). Send it again.")
            if result is None:
                continue  # the request stays, and the next tick tries again
            with closing(self._db()) as db, db:
                db.execute("UPDATE agent_requests SET done_at=?,result=? WHERE id=?", (_now(), result, r["id"]))

    def _deliver(self, project, r, session, live):
        """Carry out one request of the owner. Returns the result for the record, or None when it must wait."""
        if session["state"] not in OPEN_STATES:
            return "The session had already ended"
        if r["kind"] == "stop":
            self._stop_item(project, r)
            return "Stopped"
        if r["kind"] == "reply":
            return self._deliver_reply(project, r, session, live)
        # accept: "Close the item without publishing". A pull request that an earlier publish opened closes too, so no
        # open pull request stays behind with no session that follows it.
        self.host.close_pr(r["name"])
        self.host.stop(r["name"])
        self._set(r["session_id"], "closed", f"Accepted by {r['actor']}")
        self._close_action(project, r["work_id"], f"Accepted by {r['actor']}")
        self._move_work(project, r["work_id"], "active", "done",
                        f"Accepted by {r['actor']}; the work is on branch {r['name']} in the agent container")
        return "Accepted"

    def _stop_item(self, project, r):
        """Stop ends every open session of the item, so a stopped review does not start again."""
        stopping = [s for s in self.sessions(project, r["work_id"]) if s["state"] in OPEN_STATES]
        for s in stopping:
            # A build keeps its worktree, which holds the work; plan and review checkouts go.
            self.host.stop(s["name"]) if s["purpose"] == "build" else self.host.close(s["name"])
            self._set(s["id"], "stopped", f"Stopped by {r['actor']}")
        self._close_action(project, r["work_id"], f"Session stopped by {r['actor']}")
        if any(s["purpose"] == "build" for s in stopping):
            self._move_work(project, r["work_id"], "active", "needs_triage", f"Build stopped by {r['actor']}")
        if self.ledger.get_work(project, r["work_id"])["state"] == "needs_triage":
            # The open action keeps the item out of the plan queue, so the stop holds, and the item is not forgotten.
            self._open_action(project, r["work_id"], STOPPED_ACTION.format(id=r["work_id"]))

    def _answer_at_review_limit(self, project, work_id, answer):
        """The owner's answer to a build at the review limit, with the last review that the build has not read.
        The answer gives the build new rounds (the setting review_rounds), so a later review does not ask the owner again at once."""
        review = next(s for s in self.sessions(project, work_id) if s["purpose"] == "review")
        answer = f"The last review of your branch asked for these changes:\n\n{review['report'][:4000]}\n\n{answer}"
        for earlier in self.sessions(project, work_id):
            if earlier["purpose"] == "review" and earlier["reason"] == CHANGES:
                self._set(earlier["id"], "closed", CHANGES_AND_CONTINUED)
        return answer

    def _deliver_reply(self, project, r, session, live):
        """Give the owner's reply to the session. Returns the result, or None when the reply must wait."""
        if not _holds_slot(session["state"]) and (
                self._free(project) <= 0 or self._department_full(project, r["purpose"])):
            return None  # it gave up its slot while it waited, so it waits for a free one to work again
        answer = r["body"]
        if session["reason"] == REVIEW_LIMIT:
            answer = self._answer_at_review_limit(project, r["work_id"], answer)
        limited = self.limited()
        if session["tool"] in limited:
            kind = self._kind(project, session["purpose"], session["work_id"])
            other = self._pick_tool(project, limited, kind, other_than=session["tool"])
            if other:
                # Its tool is at the ceiling, so the answer would wait for a window to reset: another tool takes
                # over the task with the answer.
                if not self._hand_over(project, session, other, time.time(), answer=answer):
                    return None
                return f"Delivered to {other}"
        self._tell(r["name"], session["tool"], live, answer)
        self._set(r["session_id"], "working", "", since=time.time())
        return "Delivered"

    def _follow_sessions(self, project, live, host_now):
        limited = self.limited()
        for s in self.sessions(project):
            work = self.ledger.get_work(project, s["work_id"])
            # A plan session has done its job once the item has been decided in triage, by the owner or the autopilot.
            if s["purpose"] == "plan" and work["state"] != "needs_triage":
                try:
                    self.host.close(s["name"])
                except HostError as exc:
                    print(f"{s['name']}: close failed: {exc}")
                    continue
                self._set(s["id"], "closed", "The request was decided")
                self._close_action(project, s["work_id"], "The request was decided")
                continue
            try:
                tail = self.host.tail(s["name"]) if s["name"] in live else None
                report = self.host.result(s["name"])
            except HostError as exc:
                print(f"{s['name']}: could not read: {exc}")
                continue
            except ValueError as exc:
                # A report that is not JSON is no report, so the rules below for a session that stopped early apply.
                print(f"{s['name']}: report not readable: {exc}")
                report = None
            if tail is not None and tail != s["tail"]:
                s["tail"] = tail[-20000:]  # a handover below passes on this screen
                with closing(self._db()) as db, db:
                    db.execute("UPDATE agent_sessions SET tail=? WHERE id=?", (s["tail"], s["id"]))
            if s["reason"] == STALLED and live.get(s["name"], 0) > s["since"]:
                self._set(s["id"], "working", "", since=host_now)  # it works again by itself
            elif s["state"] == "finished":
                # A plan waits for triage, a build for its review or the owner, a stalled one for its next start.
                if s["reason"] in (NOT_PUBLISHED, STILL_NOT_PUBLISHED):
                    self._publish(project, s, host_now)
                elif s["reason"] in (MERGING, CHECKS_STARTED_AGAIN, QUEUED, NOT_MERGED):
                    self._follow_merge(project, s, report, host_now)
                elif s["reason"].startswith("Waits until "):  # WAITS_UNTIL
                    self._wake_at_time(project, s, report, live, host_now)
                elif s["reason"] == NOT_CLEAR_AGAIN and host_now - s["since"] >= RETRY_SECONDS:
                    self._ask_for_request_again(project, s, report, live, host_now)
            elif (isinstance(report, dict) and isinstance(report.get("at"), (int, float))
                  and report["at"] > s["report_at"]):
                self._read_report(project, s, work, report, live, host_now)
            elif s["reason"] == "Agent blocked" and isinstance(report, dict) \
                    and (blockers := self._blockers(project, s, report.get("blocked_by"))):
                # The owner has an action because nobody worked on the item that the session named. Now the factory
                # works on that item, so the session waits for it and the owner has no step.
                self._wait(project, s, blockers, host_now)
            elif s["state"] != "needs_you":  # a session that needs you waits for the owner's reply
                self._keep_at_work(project, s, live, limited, host_now)

    def _read_report(self, project, s, work, report, live, host_now):
        """Act on a new report of the session, then record it with the board forms that came with it."""
        status, summary = str(report.get("status")), str(report.get("summary", ""))[:20000]
        asks = status in ("question", "blocked")
        try:
            if status == "done":
                self._done(project, s, work, report, summary, live, host_now)
            elif status == "blocked" and (blockers := self._blockers(project, s, report.get("blocked_by"))):
                self._wait(project, s, blockers, host_now)
            elif status == "blocked" and (until := wait_until(report, host_now)):
                self._set(s["id"], "finished", WAITS_UNTIL.format(time=utc_minute(until)), since=host_now)
                self._close_action(project, s["work_id"], f"The session waits until {utc_minute(until)} UTC")
            elif asks and s["report_status"] not in ("question", "blocked"):
                self._send_back(project, s, live, host_now)
            elif asks and (fault := request_fault(report.get("request"))):
                if s["reason"] == NOT_CLEAR:
                    self._set(s["id"], "finished", NOT_CLEAR_AGAIN, since=host_now)
                    self._open_alert(f"not-clear/{project}/{s['work_id']}",
                                     f"{project}: GF-{s['work_id']}: {s['name']} asked for you again and again, and "
                                     f"the board could not give you its request, because {fault}. The board asks the "
                                     "agent again each 30 minutes. This alert closes by itself when the agent sends "
                                     "a report that the board can use. No step from you is necessary.")
                else:
                    # The restart loads the current report tool: a session from before `request` cannot send one.
                    fault += no_wait_note(report.get("blocked_by"))
                    self.host.resume(s["name"], s["tool"], SEND_BACK_NOT_CLEAR.format(fault=fault))
                    self._set(s["id"], "working", NOT_CLEAR, since=host_now)
                self._close_action(project, s["work_id"], "The session reported")
            elif asks:
                self._set(s["id"], "needs_you", f"Agent {status}", since=host_now)
                # The QA lead gets the request first, and gives the owner only what truly needs the owner.
                if self.qa_lead:
                    factory_qa.take_request(self, project, s, request_text(report["request"]), host_now)
                else:
                    self._open_action(project, s["work_id"], request_text(report["request"]))
            elif s["reason"] in (NUDGED, RESTARTED, NO_REPORT):
                self._set(s["id"], "working", "", since=host_now)
        except (HostError, LedgerConflict) as exc:
            # The report stays unread, so the next tick handles it again.
            print(f"{s['name']}: report not handled yet: {exc}")
            return
        if status == "done" and s["purpose"] == "plan" and isinstance(report.get("plan"), dict):
            summary += "\n\n" + plan_text(report["plan"])
        filled = self._fill_forms(project, s, report)
        if filled:
            summary += "\n\nBoard forms:\n" + "\n".join(filled)
        with closing(self._db()) as db, db:
            db.execute("UPDATE agent_sessions SET report=?,report_status=?,report_at=? WHERE id=?",
                       (summary, status, report["at"], s["id"]))
        self._close_alert(f"tool/{s['tool']}")  # a session that reports shows that its tool works

    def _keep_at_work(self, project, s, live, limited, host_now):
        """A working session with no new report: hand it over when its tool is at the ceiling, restart it when it
        ended, and nudge it when it was quiet for QUIET_SECONDS."""
        if s["tool"] in limited and self._wait_at_limit(project, s, live, limited, host_now):
            return
        if s["reason"] == AT_LIMIT:
            # It works again, or a window has reset: from now on a stall is handled as usual, from the nudge.
            self._set(s["id"], "working", "")
            s["reason"] = ""
        if s["reason"] in (NUDGED, RESTARTED) and live.get(s["name"], 0) > s["since"] + QUIET_SECONDS:
            # Still working five minutes after the nudge or restart: the next stall gets one again.
            self._set(s["id"], "working", "")
        elif s["name"] not in live:
            self._restart(project, s, limited, host_now)
        elif host_now - live[s["name"]] >= QUIET_SECONDS:
            if limit := model_limit(s["tail"], host_now):
                self._next_model(project, s, *limit, limited, host_now)
            else:
                self._nudge(project, s, limited, host_now)
        elif s["reason"] == NO_REPORT:
            if host_now - s["since"] >= ANSWER_SECONDS:
                self._restart(project, s, limited, host_now, REPORT_RESTART)
        elif host_now - max(s["report_at"], s["since"]) >= REPORT_SECONDS:
            try:
                self.host.send(s["name"], ASK_FOR_REPORT)
            except HostError as exc:
                print(f"{s['name']}: no report asked for: {exc}")
                return
            self._set(s["id"], "working", NO_REPORT, since=host_now)

    def _next_model(self, project, s, model, until, limited, host_now):
        """The tool stopped the session at the usage limit of its model, and its other models still work. The board
        does not choose that model before the limit resets. The session starts again on the same tool with the next
        model that the board chose, or on another tool when the board chose no other model of this tool for the
        work. The tool is not held: see _hold_tool."""
        with closing(self._db()) as db, db:
            model_choice.record_limit(db, s["tool"], model, until)
        kind = self._kind(project, s["purpose"], s["work_id"])
        if self._model(s["tool"], kind)[0] not in (None, model):
            tool = s["tool"]
        else:
            tool = self._pick_tool(project, limited, kind, other_than=s["tool"])
        if tool is None:
            self._set(s["id"], "finished", STALLED, since=host_now)
        else:
            self._hand_over(project, s, tool, host_now)

    def _wait_at_limit(self, project, s, live, limited, host_now):
        """The session's tool is at the ceiling: hand the session over to another tool, or let it wait while it is
        quiet. Returns False when it still works, so the usual rules apply."""
        other = self._pick_tool(project, limited, self._kind(project, s["purpose"], s["work_id"]), other_than=s["tool"])
        if other:
            self._hand_over(project, s, other, host_now)
            return True
        if s["name"] not in live or host_now - live[s["name"]] >= QUIET_SECONDS:
            # Every tool is at the ceiling: a nudge, restart or owner action would not help before a window resets.
            if s["reason"] != AT_LIMIT:
                self._set(s["id"], "working", AT_LIMIT)
            return True
        return False

    def _restart(self, project, s, limited, host_now, text=RESTART):
        """The session ended before it reported done, or it did not report: restart it one time, then the tool
        failed."""
        why = f"{s['name']} ended two times before it reported done"
        if s["reason"] != RESTARTED:
            try:
                self.host.resume(s["name"], s["tool"], text)
                self._set(s["id"], "working", RESTARTED, since=host_now)
                return
            except HostError as exc:
                print(f"{s['name']}: restart failed: {exc}")
                why = f"{s['name']} did not start again ({headline(str(exc))})"
        self._tool_failed(project, s, why, limited, host_now)

    def _nudge(self, project, s, limited, host_now):
        """The session was quiet for QUIET_SECONDS: remind it one time, then the tool failed."""
        if s["reason"] == NUDGED:
            if host_now - s["since"] < QUIET_SECONDS:
                return  # a nudge that the tool does not show is no activity: the nudge has five minutes too
            why = f"{s['name']} was silent for ten minutes and did not answer the reminder of the board"
            self._tool_failed(project, s, why, limited, host_now)
            return
        try:
            self.host.send(s["name"], NUDGE)
        except HostError as exc:
            print(f"{s['name']}: nudge failed: {exc}")
            return
        self._set(s["id"], "working", NUDGED, since=host_now)

    def _tool_failed(self, project, s, why, limited, host_now):
        """The tool does not keep this session at work: it ended two times, or it did not answer the nudge. A tool that
        works takes the task now when one is free, so a tool that does not work loses its work to another tool at
        once. A held tool does not take it now: when the cause is the item, the tools would pass it on
        without end. The session then stalls, and it stays on the screen: see _retry_stalled. _hand_over records a
        stall too when the other tool does not start."""
        self._hold_tool(s["tool"], why)
        other = self._pick_tool(project, limited, self._kind(project, s["purpose"], s["work_id"]), other_than=s["tool"])
        if other is None or other in self._held():
            self._set(s["id"], "finished", STALLED, since=host_now)
        else:
            self._hand_over(project, s, other, host_now)

    def _retry_stalled(self, project, host_now):
        """Start each stalled session again when it has waited RETRY_SECONDS and a slot is free. Another tool takes the
        task when one is below the ceiling, because whatever stalled the session can stall its own tool again."""
        limited = self.limited()
        for s in self.sessions(project):
            if s["reason"] != STALLED or host_now - s["since"] < RETRY_SECONDS:
                continue
            if self._free(project) <= 0 or self._department_full(project, s["purpose"]):
                continue
            other = self._pick_tool(project, limited, self._kind(project, s["purpose"], s["work_id"]), other_than=s["tool"])
            if other:
                self._hand_over(project, s, other, host_now)
            elif s["tool"] not in limited:
                try:
                    self.host.stop(s["name"])
                    self.host.resume(s["name"], s["tool"], RESTART)
                except HostError as exc:
                    print(f"{s['name']}: restart failed: {exc}")
                    self._set(s["id"], "finished", STALLED, since=host_now)  # the next try is RETRY_SECONDS from now
                    continue
                self._set(s["id"], "working", RESTARTED, since=host_now)

    def _tell(self, name, tool, live, text):
        """Give a session a message: at its prompt when it runs, otherwise as the start of its restarted conversation."""
        if name in live:
            self.host.send(name, text)
        else:
            self.host.resume(name, tool, text)

    def _send_back(self, project, s, live, host_now):
        """The first ask of a session goes back to the agent. The next report in a row that asks reaches the owner:
        report_status holds the status of the report before this one."""
        self._tell(s["name"], s["tool"], live, SEND_BACK)
        self._set(s["id"], "working", SENT_BACK, since=host_now)
        self._close_action(project, s["work_id"], "The session reported")

    def _done(self, project, s, work, report, summary, live, host_now):
        """A session reported done: a plan is approved or goes to the owner, a build goes to review, a review decides."""
        if s["purpose"] == "review":
            self._reviewed(project, s, report, summary, host_now)
            return
        if s["purpose"] == "plan":
            if not self._plan_done(project, s, work, report, summary, live, host_now):
                return  # the plan went back to its agent, or the board stopped the session
        elif pull_request := PULL_REQUEST.fullmatch(work["origin"] or ""):
            if report.get("verdict") == "approve":
                # The board merges, not the session: the session's tool refuses the merge command (GF-611, 2026-12-06).
                try:
                    self.host.merge_pr(*pull_request.groups())
                except HostError as exc:
                    self._tell(s["name"], s["tool"], live, NOT_MERGED_REVIEW.format(refusal=exc))
                    self._set(s["id"], "working", MERGE_REFUSED, since=host_now)
                    return
            # The build's work was the review on GitHub, so no branch waits for a review or a publish.
            self._set(s["id"], "closed", REVIEWED, since=host_now)
            self._close_action(project, s["work_id"], "The pull request was reviewed")
            try:
                self._move_work(project, s["work_id"], "active", "done", f"{REVIEWED}: {headline(summary, 1000)}")
            except LedgerConflict as exc:
                print(f"{s['name']}: item not moved: {exc}")
        else:
            self._set(s["id"], "finished", TO_REVIEW, since=host_now)
            self._close_action(project, s["work_id"], "The build reported done")
        # Free the container's memory; the worktree stays, and a reply restarts the conversation.
        try:
            self.host.stop(s["name"])
        except HostError as exc:
            print(f"{s['name']}: stop failed: {exc}")

    def _plan_done(self, project, s, work, report, summary, live, host_now):
        """A plan session reported done: check its plan, then apply it or give it to the owner. Returns False when
        the plan went back to its agent, or when the board stopped the session: then the session is not stopped on
        the host."""
        plan, request = report.get("plan"), None
        fields = ("recommendation", "repository", "product_question", "acceptance", *PLAN_FIELDS)
        if not (isinstance(plan, dict) and all(isinstance(plan.get(f), str) for f in fields)):
            if s["reason"] not in (ASKED_FOR_PLAN, PLAN_SENT_BACK_AGAIN):
                # A missing plan is the agent's to fix, not the owner's: ask once. The restart loads the current plugin.
                self.host.resume(s["name"], s["tool"], ASK_FOR_PLAN)
                self._set(s["id"], "working", ASKED_FOR_PLAN, since=host_now)
                return False
            need = "The plan session reported twice without the plan fields."
        elif plan["product_question"].strip() and s["report_status"] != "done":
            # shortcut: a session asked for its plan fields before has reported done, so its question is not sent
            # back; give the send back its own column when that case costs the owner requests.
            self._send_back(project, s, live, host_now)
            return False
        elif plan["product_question"].strip() and (fault := request_fault(report.get("request"))):
            self.host.resume(s["name"], s["tool"], SEND_BACK_NOT_CLEAR.format(fault=fault))
            self._set(s["id"], "working", NOT_CLEAR, since=host_now)
            return False
        elif not plan["product_question"].strip() and (repository := self._other_repository(project, plan)):
            other = self._project_of(project, repository)
            asked = None if other else self._asked_for_project(project, work["id"], repository)
            if asked and (blockers := self._blockers(project, s, [asked])):
                # The owner gets one request for each repository: this plan waits for the item that has it.
                self._wait(project, s, blockers, host_now)
                return True
            need, request = self._send_elsewhere(project, work, repository, other)
        else:
            if plan["product_question"].strip():
                request = request_text(report["request"])
            size = str(plan.get("size"))  # a plan with no size, or with an unknown one, gives a normal build
            with closing(self._db()) as db, db:
                db.execute("INSERT OR REPLACE INTO build_sizes VALUES (?,?,?)",
                           (project, s["work_id"], size if size in model_choice.SIZES else "normal"))
            need = self._approve_plan(project, work, plan, summary)
        return self._settle_plan(project, s, need, request, host_now)

    def _settle_plan(self, project, s, need, request, host_now):
        """`need` is why the owner must decide, or None when the plan was applied. A need without a request for the
        owner goes back to the agent, which can correct the plan. Returns False when the plan went back, or when the
        board stopped the session."""
        alert, label = f"plan/{project}/{s['work_id']}", f"GF-{s['work_id']}"
        if need and not request:
            # The owner gets an alert when the same session was sent back before. The time after that, the board
            # stops: the session is finished and goes on only after the owner's reply.
            if s["reason"] == PLAN_SENT_BACK_AGAIN:
                self._close_alert(alert)
                self._open_alert(alert, f"{project}: {label}: the agent did not correct its plan in two tries. "
                                        f"{need} {STOPPED}")
                self._set(s["id"], "finished", PLAN_NEEDS_OWNER, since=host_now)
                return False
            again = s["reason"] in (ASKED_FOR_PLAN, PLAN_SENT_BACK)
            self.host.resume(s["name"], s["tool"], f"Gemba board: the board cannot use your plan. {need} Correct "
                                                   "the plan and report done again.")
            if again:
                self._open_alert(alert, f"{project}: {label}: the board sent the plan back to its agent more than "
                                        f"one time. {need} No step from you is necessary.")
            self._set(s["id"], "working", PLAN_SENT_BACK_AGAIN if again else PLAN_SENT_BACK, since=host_now)
            return False
        # The request comes before the state: a finished session's report is not read again, so a request that
        # failed after the state would be lost.
        if need:
            self._open_action(project, s["work_id"], request)
        else:
            self._close_alert(alert)
        self._set(s["id"], "finished", PLAN_NEEDS_OWNER if need else APPROVAL, since=host_now)
        return True

    def _approve_plan(self, project, work, plan, summary):
        """Apply the plan's recommendation unless the owner must decide; returns why the owner must, or None once applied."""
        refusal = self._plan_refusal(project, plan)
        if refusal:
            return refusal
        recommendation = plan["recommendation"]
        key = f"autopilot/{uuid4().hex}"
        try:
            if recommendation == "ready":
                self.ledger.transition(project, ACTOR, key, work["id"], work["version"], "ready",
                                       owner=self.settings(project)["owner"], acceptance=plan["acceptance"],
                                       # The ledger records no empty field. An agent leaves a field empty when there
                                       # is nothing to say, for example no dependencies.
                                       plan={f: plan[f].strip() or "None" for f in PLAN_FIELDS}, reason=APPROVAL)
            else:
                self.ledger.transition(project, ACTOR, key, work["id"], work["version"], TRIAGE_STATE[recommendation],
                                       duplicate_of=plan.get("duplicate_of") if recommendation == "duplicate" else None,
                                       until=plan.get("until") if recommendation == "deferred" else None,
                                       reason=f"{APPROVAL}. The plan recommends {recommendation.replace('_', ' ')}: "
                                              f"{summary[:1500]}")
        except ValueError as exc:  # LedgerInvalid or LedgerConflict
            return f"The autopilot could not apply the plan ({headline(str(exc))})."
        if recommendation == "ready":
            # The build waits only for the unfinished items that the plan names on its marked first line. The ledger
            # stores each field stripped, so strip it here too.
            named = named_waits(plan["dependencies"].strip())
            self._add_blockers(project, work["id"], named)
        return None

    def _plan_refusal(self, project, plan):
        """Why the autopilot cannot apply the plan by itself, or None when it can."""
        recommendation = plan["recommendation"]
        if plan["product_question"].strip():
            return "The plan has a product question."
        if recommendation not in TRIAGE_STATE:
            return f"The plan recommends an unknown state ({recommendation[:40]})."
        if recommendation == "duplicate" and type(plan.get("duplicate_of")) is not int:
            return "The plan recommends duplicate, but it gives no item number."
        return None

    def _other_repository(self, project, plan):
        """The repository of a Ready plan for work outside this project's repository, or None.

        Agents write the repository freely, for example "Project (example/project)": every name in it must be the
        project, its repository, or the repository without its owner."""
        repository = self.target(project)[0]
        ours = {name.lower() for name in (project, repository, repository.rpartition("/")[2])}
        names = set(re.findall(r"[\w./-]+", plan["repository"].lower()))
        if plan["recommendation"] == "ready" and not (names and names <= ours):
            return plan["repository"].strip()[:140] or "another repository"
        return None

    def _project_of(self, project, repository):
        """The other board project whose repository the plan names, or None."""
        names = set(re.findall(r"[\w./-]+", repository.lower()))
        with closing(self._db()) as db:
            projects = db.execute("SELECT project, repos FROM wf_projects WHERE project<>?",
                                  (project,)).fetchall() if _table(db, "wf_projects") else []
        return next((p["project"] for p in projects for r in json.loads(p["repos"])
                     if r.lower() in names or r.lower().rpartition("/")[2] in names), None)

    def _asked_for_project(self, project, work_id, repository):
        """The other item whose open action already asks the owner for a board project of this repository, or None."""
        for a in self.ledger.list_actions(project):
            if a["kind"] == "agent" and a["state"] == "open" and a["work_id"] != work_id \
                    and a["body"].startswith(ADD_PROJECT):
                asked = a["body"].removeprefix(ADD_PROJECT).partition("? GF-")[0]
                if repository_names(asked) & repository_names(repository):
                    return a["work_id"]
        return None

    def _send_elsewhere(self, project, work, repository, other):
        """Work for another repository goes to the board project `other` of that repository: a new item there, and
        this one declined with a link to it. With no such project, the owner gets an action to add one. Returns (need,
        request) for _settle_plan."""
        if other is None:
            ours = self.target(project)[0] or project
            # The second line says that the request is not about the worth of the item: the owner declined good items
            # because the first line speaks only of the project.
            return "The work is in another repository.", (
                f"{ADD_PROJECT}{repository}? GF-{work['id']} belongs there, and the agents build only in {ours}.\n"
                "The agent planned this item and found that its work is in another repository. This request does "
                "not judge the item. Do not decline the item for this reason.\n"
                f"Recommended: add the project in Settings with Add a project, so that the work for {repository} is "
                "planned and built there.\n"
                "If you press Mark done: the agent plans the item again, and the board moves the item to the new "
                "project.\n"
                "If you send a reply: the agent follows it, for example to decline the item.")
        key = f"autopilot/move/{project}/{work['id']}"
        moved = self.ledger.capture(other, ACTOR, key, work["title"], source=f"Moved from {project}",
                                    detail=f"{work['detail'][:15000]}\n\nMoved from {project} GF-{work['id']}.",
                                    owner=self.settings(other)["owner"] or ACTOR)
        self.ledger.transition(project, ACTOR, f"{key}/decline", work["id"], work["version"], "declined",
                               reason=f"Moved to {other} as GF-{moved['id']}: the work is in {repository}")
        return None, None

    def _reviewed(self, project, review, report, summary, host_now):
        """Publish the branch and close the item when the review approves; otherwise send the findings to the build, or
        to the owner after the setting review_rounds. Host calls come first, so a failed one leaves the report for the next
        tick."""
        work_id = review["work_id"]
        sessions = self.sessions(project, work_id)
        build = next(s for s in sessions if s["purpose"] == "build")
        rounds = 1 + sum(s["purpose"] == "review" and s["reason"] == CHANGES for s in sessions)
        self.host.close(review["name"])
        if (build["state"], build["reason"]) != ("finished", TO_REVIEW):
            # A reply of the owner reached the build during the review, or the owner accepted the build. The verdict
            # is about older commits, so it does not count. The next done report of the build starts a new review.
            self._set(review["id"], "closed", "The build changed during the review")
            return
        if report.get("verdict") == "approve":
            self._set(review["id"], "closed", "Approved")
            self._set(build["id"], "finished", NOT_PUBLISHED, since=host_now)  # until the publish below succeeds
            self._publish(project, build, host_now)
        elif rounds < self._limit(project, "review_rounds"):
            self.host.resume(build["name"], build["tool"],
                             f"Gemba board: a review of your branch asked for changes.\n\n{summary}\n\n"
                             "Make them on your branch, run the tests, commit, and report done again.")
            self._set(review["id"], "closed", CHANGES)
            self._set(build["id"], "working", "", since=host_now)
        else:
            self._ask_owner_at_review_limit(project, review, build, sessions, host_now)

    def _ask_owner_at_review_limit(self, project, review, build, sessions, host_now):
        """The limit of reviews asked for changes (the setting review_rounds): the owner chooses what the build does next. The request names
        each step that the owner can take and what it causes. It gives the total of checks, so the owner sees when a
        build does not get nearer to an approval."""
        checks = 1 + sum(s["purpose"] == "review" and s["reason"] in (CHANGES, CHANGES_AND_CONTINUED) for s in sessions)
        again = "" if checks == self._limit(project, "review_rounds") else "You let the agent continue before, and each later check found more faults. "
        self._open_action(project, review["work_id"],
                          f"Choose what the agent does next: {checks} checks of its work asked for changes. {again}"
                          "Recommended: press Mark done. The agent then gets the findings of the last check and "
                          "corrects them, and a new check follows. To give the agent other instructions, or to "
                          "close the item, open the item.")
        self._set(review["id"], "closed", CHANGES)
        self._set(build["id"], "finished", REVIEW_LIMIT, since=host_now)

    def _publish(self, project, build, host_now):
        """Push an approved build and open its pull request; _follow_merge queues it once its checks pass and closes
        the item once it merges. Every tick tries again, so a fixed GitHub login or network publishes it without a new
        review. A failure that has lasted PUBLISH_PATIENCE seconds is a fault of the factory, so it is an alert and not a
        request for the owner: the owner has no decision to make."""
        work_id = build["work_id"]
        try:
            url = self.host.publish(build["name"])
        except HostError as exc:
            self._not_published(project, build, exc, host_now)
            return
        if url == "none":
            # The approved work changed no code, say a reply on a contributor's pull request, so it has no pull request
            # to wait for.
            try:
                self._move_work(project, work_id, "active", "done", f"Approved by its review. It changed no code, so "
                                                                     f"there is no pull request. Built by {build['tool']}.")
            except LedgerConflict as exc:
                print(f"{build['name']}: item not moved: {exc}")
            self._set(build["id"], "closed", NO_CHANGE)
            self._close_action(project, work_id, "Done without a code change")
            self._close_alert(f"not-published/{project}/{work_id}")
            return
        self._set(build["id"], "finished", MERGING)
        self._close_alert(f"not-published/{project}/{work_id}")
        self._close_action(project, work_id, f"Published as {url}")

    def _not_published(self, project, build, exc, host_now):
        """The publish failed. A refused branch goes back to its build. Any other failure waits for the next try, and
        after PUBLISH_PATIENCE seconds it is an alert."""
        work_id = build["work_id"]
        print(f"{build['name']}: not published yet: {exc}")
        approved = sum(s["purpose"] == "review" and s["reason"] == "Approved" for s in self.sessions(project, work_id))
        if REFUSED in str(exc) and approved < self._limit(project, "merge_tries") and self._free(project) > 0:
            # A new try each minute would fail for ever, so the build repairs it. Its next done report goes
            # through a review again. After merge_tries approved reviews the rule below tells the owner.
            try:
                self.host.resume(build["name"], build["tool"],
                                 f"Gemba board: the review approved your branch, but it was not published: {exc}. "
                                 "Repair that, commit, and report done again. The board reviews and publishes "
                                 "it again.")
            except HostError as not_sent:
                print(f"{build['name']}: not sent back: {not_sent}")
                return
            self._set(build["id"], "working", "", since=host_now)
            return
        # `build` is the row from before the approval when _reviewed calls, so its reason is not yet NOT_PUBLISHED.
        if build["reason"] == NOT_PUBLISHED and host_now - build["since"] >= PUBLISH_PATIENCE:
            self._open_alert(f"not-published/{project}/{work_id}",
                             f"{project}: GF-{work_id}: the publication of the approved work failed for 30 minutes "
                             f"({' '.join(str(exc).split())}). The board keeps trying, and other work goes on.")
            self._set(build["id"], "finished", STILL_NOT_PUBLISHED)

    def _follow_merge(self, project, build, report, host_now):
        """Put a published pull request in the merge queue once its checks pass, and close the item when it merged.
        When a check fails, it conflicts with the work branch, the queue takes it out or someone closes it, send the build back to
        fix it: its next done report goes through a review and the queue again. After merge_tries approved reviews,
        it goes to the owner instead. (The repository does not allow auto-merge, so the board waits for the checks.)
        When the build reported that the goal of the item is not reached, the merged item goes back to New requests
        and not to done: the agents plan the rest, and the items that wait for it do not start. `report` is the last report of the build."""
        try:
            pr = self._pr(build["name"])
        except (HostError, ValueError) as exc:
            print(f"{build['name']}: pull request not read: {exc}")
            return
        if not self._move_item_to_pr_state(project, build, pr, report):
            return
        if pr["state"] == "MERGED":
            self._close_merged(project, build, pr["url"])
            return
        if build["reason"] == QUEUED:
            if pr["isInMergeQueue"]:
                return  # it waits for its turn
            why = "it was closed without a merge" if pr["state"] == "CLOSED" else "the merge queue took it out"
        else:
            why = _merge_problem(pr, self.target(project)[1])
            if why is None and pr["checks"] == "SUCCESS" and pr["mergeable"] == "MERGEABLE":
                self._enqueue(project, build, pr, host_now)
                return
            if why is None:
                self._start_checks_again_or_ask_owner(project, build, pr)
                return  # its checks still run, or GitHub has not yet found whether it conflicts
            if why == "a check failed" and self._wait_for_shared_failure(project, build, host_now):
                return  # the build cannot fix a failure that its pull request shares with others
        self._send_back_not_merged(project, build, pr, why, host_now)

    def _move_item_to_pr_state(self, project, build, pr, report):
        """Make the item done when its pull request merged, or send it back to New requests when the build's last
        report says that the goal is not reached. Make it active when the pull request did not merge. Returns False when the item changed at
        the same time."""
        work_id, url = build["work_id"], pr["url"]
        item = self.ledger.get_work(project, work_id)["state"]
        try:
            if pr["state"] == "MERGED" and item == "active" and _object(report).get("goal") == "not reached":
                # shortcut: a report without `goal` counts as reached, because the report tool refuses a build's
                # done report without it. Refuse it here also when agents write reports without the tool.
                self._move_work(project, work_id, "active", "needs_triage", f"Merged as {url}, but the goal of the "
                                                                             f"item is not reached. Built by {build['tool']}.")
                # The plan session of the next try reads the item's messages, so it knows what the merge did not do.
                self.ledger.post_message(project, ACTOR, f"goal-not-reached/{url}", work_id,
                                         f"{url} merged, but the goal of the item is not reached. The build's last "
                                         f"report: {str(report.get('summary', ''))[:8000]}")
                self._open_alert(f"goal-not-reached/{project}/{work_id}",
                                 f"{project}: GF-{work_id}: {url} merged, but its agent reported that the goal of the "
                                 f"item is not reached: {headline(str(report.get('summary', '')))} The item is back "
                                 "in New requests: the agents plan the rest of the work. No step from you is necessary.")
            elif pr["state"] == "MERGED" and item == "active":
                self._move_work(project, work_id, "active", "done", f"Merged as {url}. Built by {build['tool']}, "
                                                                     "approved by its review, merged after its checks passed.")
            elif pr["state"] != "MERGED" and item == "done":  # closed before the board followed merges
                self._move_work(project, work_id, "done", "active", f"{NOT_MERGED_YET}: {url}")
        except LedgerConflict as exc:
            print(f"{build['name']}: item not moved: {exc}")
            return False
        return True

    def _close_merged(self, project, build, url):
        work_id = build["work_id"]
        self._set(build["id"], "closed", "Merged")
        self._close_action(project, work_id, f"Merged as {url}")  # the request of NOT_MERGED, when there is one
        self._close_alert(f"not-merged/{project}/{work_id}")
        try:
            self.host.close(build["name"])  # the work is merged: its worktree gives back its disk
        except HostError as exc:
            print(f"{build['name']}: close failed: {exc}")

    def _enqueue(self, project, build, pr, host_now):
        """Put the pull request in the merge queue, and record the build as QUEUED. When the rules ask for a check
        that no job reports, the build waits for a shared-failure item and the owner gets a request."""
        try:
            self.host.enqueue(build["name"])
        except HostError as exc:
            print(f"{build['name']}: not queued: {exc}")
            # The rules ask for a check that no job of this pull request reports. No build can fix that, so one
            # pull request is enough.
            missing = re.search(r'Required status check \\?"(.+?)\\?" is expected', str(exc))
            if missing:
                pr["failed"] = (pr.get("failed") or []) + [missing[1]]
                self._wait_for_shared_failure(project, build, host_now, at_least=1)
                # The owner is told at once, also while an agent tries a repair in the workflow: no merge is
                # possible until the check is there.
                branch = self.target(project)[1]
                self._ask_once_each_day(project, build["work_id"], MISSING_CHECK.format(check=missing[1], branch=branch))
            # Other refusals that the build can correct go back to it. Before, the board tried again each minute with
            # no end, and the pull request waited for hours until dev conflicted with it (GF-256, 2026-12-01).
            why = " and ".join(reason for refusal, reason in BUILD_CAN_FIX.items() if refusal in str(exc))
            if why:
                self._send_back_not_merged(project, build, pr, why, host_now)
            return
        self._set(build["id"], "finished", QUEUED)

    def _start_checks_again_or_ask_owner(self, project, build, pr):
        """When the pull request still has no check after the setting no_check_minutes, start its checks again one time.
        When it has none after that time again, ask the owner once each day to add a check: in a repository with no
        check at all the wait for the checks has no end."""
        waited = time.time() - datetime.fromisoformat(build["updated_at"].replace("Z", "+00:00")).timestamp()
        if pr["checks"] is not None or waited < 60 * self._limit(project, "no_check_minutes"):
            return
        if build["reason"] == MERGING:
            try:
                self.host.restart_checks(build["name"])
            except HostError as exc:
                print(f"{build['name']}: checks not started again: {exc}")
                return
            self._set(build["id"], "finished", CHECKS_STARTED_AGAIN)  # the wait of no_check_minutes starts again
            return
        repository, branch = self.target(project)
        self._ask_once_each_day(project, build["work_id"], NO_CHECK.format(repository=repository, branch=branch))

    def _send_back_not_merged(self, project, build, pr, why, host_now):
        """Send the build back to fix its pull request. After merge_tries approved reviews the owner gets an alert too.
        After merge_stop approved reviews the board stops: the build is finished with NOT_MERGED."""
        work_id, url, branch = build["work_id"], pr["url"], self.target(project)[1]
        approved = sum(s["purpose"] == "review" and s["reason"] == "Approved" for s in self.sessions(project, work_id))
        if approved >= self._limit(project, "merge_stop"):
            if build["reason"] != NOT_MERGED:
                self._close_alert(f"not-merged/{project}/{work_id}")
                self._open_alert(f"not-merged/{project}/{work_id}",
                                 f"{project}: GF-{work_id}: {url} did not merge after {approved} approved reviews ({why}). "
                                 f"{STOPPED}")
                self._set(build["id"], "finished", NOT_MERGED, since=host_now)
            return
        if approved >= self._limit(project, "merge_tries"):
            # The build can correct a failed check or a conflict, so the work does not wait for the owner.
            self._open_alert(f"not-merged/{project}/{work_id}",
                             f"{project}: GF-{work_id}: {url} did not merge after {approved} approved reviews ({why}). "
                             "The board sent it back to its agent again. No step from you is necessary.")
        # It waits for a free slot, and for the reviews that wait: _start_sessions runs after this, so a send-back
        # would take each freed slot first, and its own done report would add one more review to the wait.
        if (self._free(project) <= 0 or self._department_full(project, "build")
                or any(purpose == "review" for purpose, _ in self.queue(project))):
            return
        failed = "".join(f" Failed check: {check}." for check in pr.get("failed") or [])
        try:
            self.host.resume(build["name"], build["tool"],
                             f"Gemba board: your pull request {url} did not merge: {why}.{failed} Find out why: gh pr checks "
                             f"{url}, and git fetch origin {branch} for a conflict. Fix it on your branch, run the tests, "
                             "commit, and report done again. Fix the code of each open review conversation: GitHub then "
                             "resolves it. Do not resolve a conversation yourself. When a note is wrong, reply to it with "
                             "the reason and name it in your report: the review decides. The board reviews it and merges "
                             "it again. A failed merge alone does not change the goal: keep goal: reached when the work "
                             "does all that the item asks.")
        except HostError as exc:
            print(f"{build['name']}: not sent back: {exc}")
            return
        self._close_action(project, work_id, "The board sent the pull request back to its agent")  # a request of NOT_MERGED
        self._set(build["id"], "working", "", since=host_now)

    # ---- sessions that wait for other items ----

    def _pr(self, name):
        if name not in self._prs:
            self._prs[name] = self.host.pr_state(name)
        return self._prs[name]

    def _waits(self, project):
        """The items that each waiting session waits for: {session id: [item, ...]}."""
        waits = {}
        with closing(self._db()) as db:
            for row in db.execute("SELECT w.session_id,w.work_id FROM agent_waits w JOIN agent_sessions s "
                                  "ON s.id=w.session_id WHERE s.project=? ORDER BY w.work_id", (project,)):
                waits.setdefault(row["session_id"], []).append(row["work_id"])
        return waits

    def _awaitable(self, project):
        """The items that a session can wait for: not finished, and an agent works on the item or the autopilot starts
        one by itself. A wait for another item would have no end: an item that the owner stopped is a new request
        again, and no agent starts on it."""
        worked_on = {s["work_id"] for s in self.sessions(project)} | {w["id"] for _, w in self.queue(project)}
        return {w["id"] for w in self.ledger.list_work(project) if w["state"] in UNFINISHED and w["id"] in worked_on}

    def _blockers(self, project, s, blocked_by):
        """The items from a blocked report's blocked_by that the session can wait for: other items of the project
        that the factory still works on, and that do not wait for this session's item in turn. Without one, the
        report goes to the owner as before."""
        if not isinstance(blocked_by, list):
            return []
        self._drop_blockers_on(project, s["work_id"], [b for b in blocked_by if type(b) is int])
        awaitable = self._awaitable(project)
        blockers = sorted({b for b in blocked_by if type(b) is int and b in awaitable and b != s["work_id"]})
        # Two items that wait for each other would wait for ever, so follow each wait to its end first.
        if s["work_id"] in reached(self._item_waits(project), blockers):
            return []
        return blockers

    def _item_waits(self, project):
        """The items that each item waits for: {item: [item, ...]}. An item waits for its work_blockers rows and for
        the items that its open sessions wait for."""
        waits, waits_for = self._waits(project), defaultdict(list)
        for session in self.sessions(project):
            waits_for[session["work_id"]] += waits.get(session["id"], [])
        with closing(self._db()) as db:
            for r in db.execute("SELECT work_id,blocker FROM work_blockers WHERE project=?", (project,)):
                waits_for[r["work_id"]].append(r["blocker"])
        return waits_for

    def _drop_blockers_on(self, project, work_id, items):
        """Delete each work_blockers row that makes one of items wait for work_id, directly or through other items
        and their waiting sessions. A session of work_id reports that it waits for items, so such a row would hold
        them all for ever. The row is the weaker fact: it comes from a GF number in a plan's dependencies text, which
        can name an item only as background, for example "GF-259 and GF-260 wait for this item"."""
        waits_for = self._item_waits(project)
        with closing(self._db()) as db, db:
            for r in db.execute("SELECT work_id,blocker FROM work_blockers WHERE project=? ORDER BY work_id,blocker",
                                (project,)).fetchall():
                if r["work_id"] in reached(waits_for, items) and work_id in reached(waits_for, [r["blocker"]]):
                    db.execute("DELETE FROM work_blockers WHERE project=? AND work_id=? AND blocker=?",
                               (project, r["work_id"], r["blocker"]))
                    waits_for[r["work_id"]].remove(r["blocker"])  # so a row that no longer closes a loop stays
                    print(f"GF-{r['work_id']} no longer waits for GF-{r['blocker']}: the wait held GF-{work_id} for ever")

    def _waiting_items(self, project):
        """The items that wait for an unfinished item of work_blockers. No session starts on them, so a part of a
        split is planned against the code that the part before it merged, and a build does not start before the
        work it needs."""
        work = self.ledger.list_work(project)
        unfinished = {w["id"] for w in work if w["state"] in UNFINISHED}
        with closing(self._db()) as db:
            rows = db.execute("SELECT work_id,blocker FROM work_blockers WHERE project=?", (project,)).fetchall()
        return {r["work_id"] for r in rows if r["blocker"] in unfinished} | plan_gated(work)

    def _add_blockers(self, project, work_id, blockers):
        """Record that work_id waits for each item of blockers that exists and is not finished. A blocker that waits
        for work_id in turn, directly, through other items or through a waiting session, is left out, because the
        items would wait for each other for ever. Returns the items recorded."""
        unfinished = {w["id"] for w in self.ledger.list_work(project) if w["state"] in UNFINISHED}
        waits_for = self._item_waits(project)
        with closing(self._db()) as db, db:
            recorded = []
            for blocker in sorted(set(blockers) & unfinished - {work_id}):
                if work_id in reached(waits_for, [blocker]):
                    continue
                db.execute("INSERT OR IGNORE INTO work_blockers VALUES (?,?,?)", (project, work_id, blocker))
                waits_for[work_id].append(blocker)
                recorded.append(blocker)
            return recorded

    def _wait(self, project, s, blockers, host_now):
        items = ", ".join(f"GF-{b}" for b in blockers)
        self._set(s["id"], "finished", WAITS.format(items=items), since=host_now, waits=blockers)
        self._close_action(project, s["work_id"], f"The session waits for {items}")
        print(f"{s['name']}: waits for {items}")

    def _wake_waiting(self, project, live, host_now):
        """Wake each session whose wait is over: every item it waited for is done or closed, or the factory no longer
        works on it. First drop each plan wait that makes an item wait for a waiting session's item in turn: a plan
        approved after the session's report can name that item, and both would wait for ever."""
        waits = self._waits(project)
        if not waits:
            return
        for s in self.sessions(project):
            if waits.get(s["id"]):
                self._drop_blockers_on(project, s["work_id"], waits[s["id"]])
        states = {w["id"]: w["state"] for w in self.ledger.list_work(project)}
        awaitable = self._awaitable(project)
        for s in self.sessions(project):
            blockers = waits.get(s["id"], [])
            if not blockers or any(b in awaitable for b in blockers):
                continue
            if self._free(project) <= 0 or self._department_full(project, s["purpose"]):
                continue  # it waits for a free slot, as an owner's reply does
            text = WOKEN.format(items=", ".join(f"GF-{b} is {states[b].replace('_', ' ')}" for b in blockers),
                                branch=self.target(project)[1])
            try:
                self._tell(s["name"], s["tool"], live, text)
            except HostError as exc:
                print(f"{s['name']}: not woken: {exc}")
                continue
            self._set(s["id"], "working", "", since=host_now)

    def end_wait(self, project, work_id, why, live, host_now):
        """The QA lead ends the wait of an item whose work does not need what it waits for ("Do not
        let a wait leave the factory idle"). The item no longer waits for other items, and its session that waits for
        items or for a time wakes. The queue then starts the item in roadmap order. A plan gate stays. Returns what it
        did, for the lead's record."""
        if work_id in plan_gated(self.ledger.list_work(project)):
            return f"GF-{work_id} waits for a plan gate. Only the gate's items end that wait, so it stays."
        done = []
        with closing(self._db()) as db, db:
            dropped = [r["blocker"] for r in db.execute(
                "SELECT blocker FROM work_blockers WHERE project=? AND work_id=? ORDER BY blocker", (project, work_id))]
            db.execute("DELETE FROM work_blockers WHERE project=? AND work_id=?", (project, work_id))
        if dropped:
            done.append("no longer waits for " + ", ".join(f"GF-{b}" for b in dropped))
        waits = self._waits(project)
        for s in self.sessions(project, work_id):
            for_time = s["state"] == "finished" and s["reason"].startswith("Waits until ")  # WAITS_UNTIL
            if not (waits.get(s["id"]) or for_time):
                continue
            if self._free(project) <= 0 or self._department_full(project, s["purpose"]):
                done.append(f"{s['name']} still waits: no place is free")
                continue
            branch = self.target(project)[1]
            items = ", ".join(f"GF-{b}" for b in waits.get(s["id"], []))
            try:
                self._tell(s["name"], s["tool"], live, WAIT_ENDED.format(why=why, branch=branch) if for_time else
                           WOKEN.format(items=f"{items} (the factory QA lead ended this wait: {why})", branch=branch))
            except HostError as exc:
                done.append(f"{s['name']} not woken: {exc}")
                continue
            self._set(s["id"], "working", "", since=host_now)
            done.append(f"woke {s['name']}")
        return f"GF-{work_id}: " + ("; ".join(done) if done else "it waits for no other item")

    def _wake_at_time(self, project, s, report, live, host_now):
        """Wake a session that waits for a time when that time has come or when it reported again, and a slot is
        free."""
        same_report = isinstance(report, dict) and report.get("at") == s["report_at"]
        if same_report and (wait_until(report, host_now) or 0) > host_now:
            return
        if self._free(project) <= 0 or self._department_full(project, s["purpose"]):
            return  # it waits for a free slot, as an owner's reply does
        try:
            self._tell(s["name"], s["tool"], live, WAIT_OVER.format(branch=self.target(project)[1]))
        except HostError as exc:
            print(f"{s['name']}: not woken: {exc}")
            return
        self._set(s["id"], "working", "", since=host_now)

    def _ask_for_request_again(self, project, s, report, live, host_now):
        """Tell a session that waits after NOT_CLEAR_AGAIN the fault of its report again, when a slot is free. Its
        reason is NOT_CLEAR again, so the next report without the board's form makes it wait again, and its alert
        stays open."""
        if self._free(project) <= 0 or self._department_full(project, s["purpose"]):
            return
        report = report if isinstance(report, dict) else {}
        fault = (request_fault(report.get("request")) or "its request is not clear") + no_wait_note(report.get("blocked_by"))
        try:
            self._tell(s["name"], s["tool"], live, SEND_BACK_NOT_CLEAR.format(fault=fault))
        except HostError as exc:
            print(f"{s['name']}: not woken: {exc}")
            return
        self._set(s["id"], "working", NOT_CLEAR, since=host_now)

    def _wait_for_shared_failure(self, project, build, host_now, at_least=SHARED_FAILURES):
        """When a check that fails on this build's pull request fails on others too, make the build wait for one
        board item about that check, and say whether it waits. So the builds do not each try to fix a failure that
        is on the work branch."""
        try:
            failed = sorted(set(self._pr(build["name"]).get("failed") or []))
        except (HostError, ValueError) as exc:
            print(f"{build['name']}: pull request not read: {exc}")
            return False
        if not failed:
            return False
        work = self.ledger.list_work(project)
        titles = {SHARED_TITLE.format(check=check): check for check in failed}
        item = next((w for w in work if w["title"] in titles and w["state"] in UNFINISHED), None)
        if item is None:
            today = _now()[:10]
            item = self._capture_shared_failure(project, build, failed, at_least, today,
                                                {w["title"] for w in work if w["created_at"][:10] == today})
        if item is None or not self._blockers(project, build, [item["id"]]):
            return False
        self._wait(project, build, [item["id"]], host_now)
        return True

    def _ask_once_each_day(self, project, work_id, about):
        """Give the owner one request each day for a cause that stops each merge and that no build can repair: `about`
        is MISSING_CHECK or NO_CHECK. The request is on the first item that meets the cause. The other pull requests
        try again each minute without a word, and each merges by itself when the repository is corrected."""
        today = _now()[:10]
        if not any(a["kind"] == "agent" and a["created_at"][:10] == today and a["body"].endswith(about)
                   for a in self.ledger.list_actions(project)):
            self._open_action(project, work_id, f"GF-{work_id}: {about}")

    def _capture_shared_failure(self, project, build, failed, at_least, today, todays_titles):
        """A new item for the first of these checks that fails on at_least pull requests, or None. A check
        gets one item each day: when that item closed and the check still fails, the builds go on as before, and
        after their reviews to the owner. So an item that closes without a fix cannot start the same wait again and again."""
        others = [s for s in self.sessions(project) if s["purpose"] == "build" and s["state"] == "finished"
                  and s["reason"] in (MERGING, CHECKS_STARTED_AGAIN, NOT_MERGED) and s["id"] != build["id"]]
        for check in failed:
            urls = [self._pr(build["name"])["url"]] + self._urls_that_fail(check, others)
            title = SHARED_TITLE.format(check=check)
            if len(urls) >= at_least and title not in todays_titles:
                return self.ledger.capture(
                    project, ACTOR, f"autopilot/shared-failure/{today}/{check}", title, source="Flow signal",
                    owner=self.settings(project)["owner"] or ACTOR,
                    detail=SHARED_DETAIL.format(check=check, branch=self.target(project)[1],
                                                urls="\n".join(f"- {url}" for url in urls)))
        return None

    def _urls_that_fail(self, check, builds):
        """The pull request addresses of these builds on which the check fails."""
        urls = []
        for build in builds:
            try:
                pr = self._pr(build["name"])
            except (HostError, ValueError):
                continue
            if check in (pr.get("failed") or []):
                urls.append(pr["url"])
        return urls

    def _free(self, project):
        """How many more sessions may work now."""
        taken = sum(_holds_slot(s["state"]) for s in self.sessions(project))
        return self.settings(project)["max_sessions"] - taken

    def plan_roadmap(self, project, today):
        """Give each request its roadmap days, from the number of agents that work at once, the order of the
        roadmap, the requests that each one waits for, and the measured days for one pull request.

        Days that a person or an agent set stay as they are, and days that a person cleared are planned again. A
        request that an agent works on keeps its start day.
        A deferred request starts on the date it comes back. Another request that is set aside goes after the end
        of the open work. A closed
        request that has no days gets the days of its creation and of its last change.
        The first days of a request stay in the history, so the roadmap shows how far the plan moved.
        shortcut: with no completed request, all days in the queue move one day each day; save them less often when
        the history of the requests becomes hard to read.
        """
        dates, set_by = self.ledger.work_dates(project), self.ledger.scheduled_by(project)
        work = [w for w in self.ledger.list_work(project) if w["kind"] == "request"]
        closed = {w["id"] for w in work if w["state"] in ("done", "declined", "duplicate")}
        still_open = {w["id"] for w in work} - closed
        with closing(self._db()) as db:
            sizes = {r["work_id"]: r["size"] for r in
                     db.execute("SELECT work_id, size FROM build_sizes WHERE project=?", (project,))}
            waits = defaultdict(set)
            for r in db.execute("SELECT work_id, blocker FROM work_blockers WHERE project=?", (project,)):
                waits[r["work_id"]].add(r["blocker"])
            # The days from the first session of a completed request to its end. Most of them had one pull request.
            spent = [r["days"] for r in db.execute(
                "SELECT julianday(w.updated_at) - julianday(min(s.started_at)) AS days FROM work w JOIN agent_sessions s "
                "ON s.project=w.project AND s.work_id=w.id WHERE w.project=? AND w.state='done' GROUP BY w.id",
                (project,))]
        days_each = statistics.median(spent) if len(spent) >= 5 else 1.0
        days = lambda w: PULL_REQUESTS.get(sizes.get(w["id"]), 3) * days_each
        queue = []
        for w in sorted(work, key=plan_order(dates)):
            if w["state"] in UNFINISHED:
                named = named_waits(w["detail"])
                queue.append(dict(id=w["id"], days=days(w), waits=(waits[w["id"]] | set(named)) & still_open))
        plan = forecast(queue, self.settings(project)["max_sessions"], today)
        end = max((target for _, target in plan.values()), default=today)
        until = self.ledger.deferred_until(project)
        for w in work:
            if w["id"] in closed:
                plan[w["id"]] = (date.fromisoformat(w["created_at"][:10]), date.fromisoformat(w["updated_at"][:10]))
            elif w["state"] not in UNFINISHED:
                start = date.fromisoformat(until[w["id"]]) if until.get(w["id"]) else end
                plan[w["id"]] = (start, start + timedelta(days=int(days(w))))
        active = {w["id"] for w in work if w["state"] == "active"}
        for item, (start, target) in plan.items():
            now = dates.get(item, {})
            # Version 0 is the days that a request gets at its creation: nobody set them.
            if now.get("start") and now["version"] and (item in closed or set_by.get(item) != ACTOR):
                continue
            if item in active and now.get("start"):
                start = date.fromisoformat(now["start"])
                target = max(target, start)
            if (now.get("start"), now.get("target")) != (start.isoformat(), target.isoformat()):
                try:
                    self.ledger.schedule(project, ACTOR, f"forecast/{uuid4().hex}", item, now.get("version", 0),
                                         start.isoformat(), target.isoformat())
                except LedgerConflict:
                    pass  # a person set the days in this minute, and those days stay

    def queue(self, project):
        """The work the autopilot starts next, as (purpose, item): finishing work first, so reviews, then builds,
        then new plans; each in the roadmap's order, so the roadmap shows the queue."""
        sessions = self.sessions(project)
        # An item in New requests that has an open session or an open request to the owner is in hand. Each other
        # one is planned, also when it comes back after earlier sessions: no item stays there forgotten.
        planned = {s["work_id"] for s in sessions} | {a["work_id"] for a in self.ledger.list_actions(project)
                                                       if a["kind"] == "agent" and a["state"] == "open"}
        building = {s["work_id"] for s in sessions if s["purpose"] == "build"}
        reviewing = {s["work_id"] for s in sessions if s["purpose"] == "review"}
        to_review = {s["work_id"] for s in sessions if s["purpose"] == "build" and s["state"] == "finished"
                     and s["reason"] == TO_REVIEW and s["work_id"] not in reviewing}
        work = sorted(self.ledger.list_work(project), key=plan_order(self.ledger.work_dates(project)))
        protected = re.compile(r".*/todo/(%s)" % "|".join(map(str, PROTECTED_TODOS)))
        allowed = [w for w in work if w["kind"] == "request" and not protected.fullmatch(w["origin"] or "")
                   and not w["title"].startswith(SIZE_REQUEST)]  # a size request is the owner's, in each state
        waiting = self._waiting_items(project)
        queue = ([("review", w) for w in allowed if w["id"] in to_review]
                 + [("build", w) for w in allowed if w["state"] == "ready" and w["id"] not in building | waiting]
                 + [("plan", w) for w in allowed if w["state"] == "needs_triage" and w["id"] not in planned | waiting])
        # The items that sessions wait for go before all others, also a plan before a build, so a wait ends soon.
        awaited = {item for items in self._waits(project).values() for item in items}
        return sorted(queue, key=lambda entry: entry[1]["id"] not in awaited)

    def _size_departments(self, project, now):
        """Keep the size of each department at its work. The owner approves each size. Up to the approved size the
        autopilot adds an agent by itself, so that no work waits for the owner's reply.

        - Work waits and the department is full, below its approved size: the size goes up by one, at once.
        - The same at its approved size, or with the whole factory full, for the setting department_short_minutes: one request to the owner.
        - A free agent and no waiting work for the setting department_idle_hours: one request to the owner to remove one agent, never
          below one. The approved size stays.
        This runs after _start_sessions, so "full" means that this tick could start no more work."""
        settings = self.settings(project)
        total, factory_full = settings["max_sessions"], self._free(project) <= 0
        with closing(self._db()) as db:
            rows = {r["role"]: r for r in db.execute("SELECT * FROM department_sizes WHERE project=?", (project,))}
        departments = self.departments(project)
        # One open request at most asks for a higher total.
        total_asked = any(d["request"] and rows[d["role"]]["ask_total"] for d in departments)
        for d in departments:
            role, size, approved = d["role"], d["slots"], d["approved"]
            row = rows.get(role) or dict(short_since=None, idle_since=None, request=None, ask_total=None, ask_after=0)
            name = DEPARTMENT_NAMES[role]
            full = size is not None and d["holds"] >= size
            short = d["waiting"] > 0 and (full or factory_full)
            idle = d["waiting"] == 0 and size is not None and d["holds"] < size and size > 1
            if short and full and size < approved:
                # An open request does not stop this step: work does not wait for the owner's reply.
                self._change_size(project, role, size + 1, approved,
                                  f"The factory raised {name} from {size} to {size + 1} agents: work waited.")
                continue
            if d["request"]:
                continue  # one open request for each department
            if row["request"]:
                row = self._forget_answered_size_request(project, role, row, now)
            short_since = (row["short_since"] or now) if short else None
            idle_since = (row["idle_since"] or now) if idle else None
            self._save_size(project, role, short_since=short_since, idle_since=idle_since)
            if settings["owner"] is None or now < row["ask_after"]:
                continue  # nobody gets a request, or the owner declined one a short time ago
            if idle and now - idle_since >= 3600 * self._limit(project, "department_idle_hours"):
                self._ask_for_size(project, role, d["waiting"], size, size - 1, total, None)
            elif short and now - short_since >= 60 * self._limit(project, "department_short_minutes"):
                ask_size = approved + 1 if full else None
                ask_total = total + 1 if factory_full or (ask_size or 0) > total else None
                # shortcut: at MAX_SESSIONS_LIMIT the autopilot does not ask; raise that limit in the code first.
                if ask_total and (total_asked or ask_total > MAX_SESSIONS_LIMIT):
                    continue
                purpose = next(kind for kind, department in DEPARTMENTS.items() if department == role)
                if set(TOOLS) <= self.limited() | self._barred(purpose):
                    continue  # more agents cannot start: each tool that does this work is at its usage limit
                self._ask_for_size(project, role, d["waiting"], size, ask_size, total, ask_total)
                total_asked = total_asked or bool(ask_total)

    def _forget_answered_size_request(self, project, role, row, now):
        """Clear the owner's answered size request. After Decline the autopilot does not ask again for
        the setting size_declined_days. Returns the row as it is now."""
        declined = self.ledger.get_work(project, row["request"])["state"] == "declined"
        declined_seconds = 86400 * self._limit(project, "size_declined_days")
        row = {**row, "request": None, "ask_after": now + declined_seconds if declined else row["ask_after"]}
        self._save_size(project, role, request=None, ask_size=None, ask_total=None, ask_after=row["ask_after"])
        return row

    def _change_size(self, project, role, size, approved, note):
        """The autopilot changes the size of a department by itself. The approved size stays."""
        Workflow(self.ledger).set_capacity(project, ACTOR, f"autopilot/{uuid4().hex}", role, size)
        self._save_size(project, role, approved=approved, short_since=None, idle_since=None, note=note, noted_at=_now())

    def _ask_for_size(self, project, role, waiting, size, ask_size, total, ask_total):
        """Put one request for another size of a department in My actions, with Approve and Decline (see decide)."""
        name = DEPARTMENT_NAMES[role]
        waits = "1 item waits" if waiting == 1 else f"{waiting} items wait"
        at_total = f"The factory is at its total of {total} agent{'s' if total > 1 else ''} at one time"
        if ask_size is not None and ask_size < size:
            title = f"remove one agent from {name}"
            text = (f"Remove one agent from {name}? No work waited for {self._limit(project, 'department_idle_hours')} hours. {name} then runs "
                    f"{ask_size} agent{'s' if ask_size > 1 else ''} at one time, not {size}. "
                    "The factory adds the agent again by itself when work waits.")
        elif ask_size is None:
            title = f"add one agent to the factory for {name}"
            text = f"Add one agent to the factory? {waits} for {name}. {at_total}, so the total goes up to {ask_total}."
        elif ask_total is None:
            title = f"add one agent to {name}"
            text = f"Add one agent to {name}? {waits}. {name} then runs {ask_size} agents at one time, not {size}."
        else:
            title = f"add one agent to {name}"
            text = f"Add one agent to {name}? {waits}. {at_total}, so the total goes up to {ask_total} also."
        if ask_size is None or ask_size > size:
            text += " This raises the cost of agent runs."
        key = f"autopilot/size/{uuid4().hex}"
        work = self.ledger.capture(project, ACTOR, key, SIZE_REQUEST + title, detail=text, source="Autopilot",
                                   owner=self.settings(project)["owner"])
        # No agent plans an item in Needs a look first, so nothing happens until the owner approves.
        self.ledger.transition(project, ACTOR, f"{key}/park", work["id"], work["version"], "discovery",
                               reason="Another size of the department waits for the owner's approval")
        self._open_action(project, work["id"], text)
        self._save_size(project, role, request=work["id"], ask_size=ask_size, ask_total=ask_total)

    def _save_size(self, project, role, **columns):
        with closing(self._db()) as db, db:
            db.execute("INSERT OR IGNORE INTO department_sizes(project,role) VALUES (?,?)", (project, role))
            db.execute(f"UPDATE department_sizes SET {','.join(f'{c}=?' for c in columns)} WHERE project=? AND role=?",
                       (*columns.values(), project, role))

    def _department_full(self, project, purpose):
        """Whether the department of this kind of session holds its WIP limit's worth of items already."""
        role = DEPARTMENTS[purpose]
        with closing(self.ledger._connect()) as db:
            if not _table(db, "dispatch_roles"):
                return False
            row = db.execute("SELECT slots FROM dispatch_roles WHERE project=? AND role=?", (project, role)).fetchone()
            return row is not None and len(_load(db, project, role)) >= row["slots"]

    def _prompt(self, project, purpose, work, name):
        repository, branch = self.target(project)
        if purpose == "plan":
            written = [m for m in self.ledger.messages(project, work["id"]) if m["visibility"] == "public"]
            return plan_prompt(work, name, repository, written)
        if purpose == "build" and PULL_REQUEST.fullmatch(work["origin"] or ""):
            return pr_review_prompt(work, name, branch)
        if purpose == "build":
            return build_prompt(self.ledger, project, work, name, repository, branch)
        return self._review_prompt(project, work, name, branch)

    def _review_prompt(self, project, work, name, branch):
        """The prompt of a review session, with the build and the changes that earlier reviews asked for."""
        sessions = self.sessions(project, work["id"])
        build = next(s for s in sessions if s["purpose"] == "build")
        earlier = [s["report"] for s in reversed(sessions)  # sessions come newest first
                   if s["purpose"] == "review" and s["reason"] in (CHANGES, CHANGES_AND_CONTINUED)]
        return review_prompt(self.ledger, project, work, name, build, branch, earlier)

    def _record_usage(self, usage):
        with closing(self._db()) as db, db:
            db.executemany("INSERT INTO agent_usage VALUES (?,?,?,?,?) ON CONFLICT(tool,window_minutes) DO UPDATE SET "
                           "used_percent=excluded.used_percent,resets_at=excluded.resets_at,observed=excluded.observed",
                           readings(usage))

    def _record_tools(self, report):
        """Keep the agent host's report of its tools, as gemba-session tools prints it."""
        with closing(self._db()) as db, db:
            db.execute("DELETE FROM agent_tools")  # a tool that the script no longer reports is gone
            db.executemany("INSERT INTO agent_tools VALUES (?,?,?,?,?,?,?)",
                           [(tool, t["installed"], t["version"], t["signed_in"], time.time(), t.get("title") or "",
                             t.get("plugin"))
                            for tool, t in report.items()])
            model_choice.record_tool_models(db, report)

    def _record_tokens(self, report):
        """Keep the tokens of each tool and day, as gemba-session tokens prints them. The tools remove old records, so
        a later count of a day can be lower: the highest count of a day stays."""
        rows = [(tool, day, tokens, time.time()) for tool, days in _object(report).items()
                for day, tokens in _object(days).items() if type(tokens) is int]
        with closing(self._db()) as db, db:
            db.executemany("INSERT INTO agent_tokens VALUES (?,?,?,?) ON CONFLICT(tool,day) DO UPDATE SET "
                           "tokens=max(tokens,excluded.tokens),observed=excluded.observed", rows)

    def _read_model_scores(self):
        """Read the data of Artificial Analysis one time each day, when this installation has a key for it."""
        with closing(self._db()) as db:
            settings = model_choice.settings(db)
        if not settings["key"] or time.time() - settings["read_at"] < model_choice.READ_SECONDS:
            return
        try:
            rows, error = self.read_models(settings["key"]), ""
        except model_choice.ReadError as exc:
            rows, error = None, str(exc)
        with closing(self._db()) as db, db:
            model_choice.record_read(db, rows, error)
        if error:
            self._open_alert(MODELS_NOT_READ, f"The board could not read the model scores of Artificial Analysis ({error}). "
                                              "The scores of the last good read stay in use and get older. The board tries "
                                              "again each day. When the key is refused, enter a new key in Settings, under "
                                              "Models. This alert closes by itself after a good read.")
        else:
            self._close_alert(MODELS_NOT_READ)
        print(f"models: {error or f'{len(rows)} read'}")

    def _update_one_tool(self, live):
        """Run the update command of one tool that is due: it is installed, the board started no update of it in the
        last UPDATE_SECONDS, and none of its sessions is on the screen, because a tool must not change under a session
        that runs. One tool in each run of the timer, so that a run stays short.
        shortcut: the factory chat on OpenCode is not a session, so an update can interrupt one answer; count the chat
        as busy when that happens."""
        with closing(self._db()) as db:
            busy = {r["tool"] for r in db.execute(f"SELECT name, tool FROM agent_sessions WHERE state IN {OPEN_STATES}")
                    if r["name"] in live}
        due = [t for t in self.tools() if t["installed"] and t["tool"] not in busy
               and time.time() - (t["tried"] or 0) >= UPDATE_SECONDS]
        if not due:
            return
        tool, before = due[0]["tool"], due[0]["version"]
        try:
            self.host.update(tool)
            report = self.host.tools()
            self._record_tools(report)
            after = report[tool]["version"]
            result = "No new version" if after == before else f"{before} → {after}"
            self._close_alert(f"update/{tool}")
        except (HostError, ValueError, KeyError) as exc:
            if str(exc) == "not supported":  # the answer of a harness whose tool has no update command (harnesses/README.md)
                result = "The tool has no update command"
            else:
                result = f"Failed: {headline(str(exc))}"
                # An alert, not a work item: no agent can repair the agent host from the repository.
                self._open_alert(f"update/{tool}", f"{tool.capitalize()} needs an update by hand. The board could not "
                                                   f"update this tool ({headline(str(exc))}). Update it on the computer "
                                                   "where the agents run. The board tries again each day.")
        with closing(self._db()) as db, db:
            db.execute("INSERT INTO agent_tool_updates VALUES (?,?,?)", (tool, time.time(), result))
        print(f"{tool}: update: {result}")

    def _hand_over(self, project, s, tool, host_now, answer=None):
        """Its tool is at the usage ceiling, or the session stalled: the same session goes on with another tool, in the
        same worktree, with the owner's answer to its last report when there is one. Whether the new session started."""
        work = self.ledger.get_work(project, s["work_id"])
        repository, branch = self.target(project)
        prompt = self._prompt(project, s["purpose"], work, s["name"]) + HANDOVER.format(
            old=s["tool"], branch=branch, tail=s["tail"][-4000:])
        if answer is not None:
            prompt += ANSWER.format(report=s["report"][:4000], answer=answer)
        model, effort = self._model(tool, self._kind(project, s["purpose"], s["work_id"]))
        try:
            self.host.stop(s["name"])
            self.host.start(s["name"], tool, prompt, repository, branch, model, effort)
        except HostError as exc:
            print(f"{s['name']}: handover to {tool} failed: {exc}")
            self._set(s["id"], "finished", STALLED, since=host_now)
            return False
        with closing(self._db()) as db, db:
            db.execute("UPDATE agent_sessions SET tool=?,model=?,effort=? WHERE id=?", (tool, model or "", effort or "", s["id"]))
        self._set(s["id"], "working", HANDED_OVER.format(old=s["tool"]), since=host_now)
        print(f"{s['name']}: handed over from {s['tool']} to {tool}")
        return True

    def _start_sessions(self, project, host_now):
        no_start = f"no-start/{project}"  # the alert "new agents cannot start"
        queue = self.queue(project)
        if not queue:
            self._close_alert(no_start)  # nothing waits for an agent
            return
        free = self._free(project)
        limited = self.limited()
        if free <= 0 or set(TOOLS) <= limited:
            return
        unusable = self._unusable()
        failed = {}  # each tool that did not start a session in this tick, and why
        # Why the last of them did not start. When no tool was tried, each tool is at its ceiling or not usable.
        reason = "not installed or not signed in: " + ", ".join(sorted(unusable)) if unusable else None
        not_started = 0  # the items that no tool started in this tick
        started = 0
        # The last free place goes to a plan when items wait for one and no plan runs. Without this, builds and
        # reviews can hold all places while many new items wait for a plan. A factory of one place has no place to keep.
        planning = any(s["purpose"] == "plan" and _holds_slot(s["state"]) for s in self.sessions(project))
        keep_for_plan = (self.settings(project)["max_sessions"] > 1 and any(p == "plan" for p, _ in queue)
                         and not self._department_full(project, "plan"))
        for purpose, w in queue:
            if free <= 0:
                break
            if purpose != "plan" and free == 1 and keep_for_plan and not planning:
                continue
            kind = self._kind(project, purpose, w["id"])
            if not self._may_start(project, purpose, kind, limited, unusable):
                continue
            name = f"gf-{w['id']}" + {"plan": "-plan", "build": "", "review": "-review"}[purpose]
            tool, model, effort = self._start_with_a_tool(project, purpose, w, name, kind, limited, unusable, failed)
            if failed:
                reason = list(failed.values())[-1]
            if tool is None:
                # The autopilot stays on and the next tick tries again. The owner gets one alert, not one for each
                # tick. It is not a request on the item: the cause is in the factory, and the alert closes by itself.
                self._open_alert(no_start, f"{project}: {NO_START}. GF-{w['id']} did not start ({reason}). The autopilot "
                                           "stays on and tries again each minute. This alert closes by itself.")
                not_started += 1
                if not_started == 2:
                    break  # the cause is not one item, so the next item would not start either
                # The cause can be this item alone (say, the branch of its build is gone), so one more item is tried.
                # shortcut: two items that cannot start hold all other starts; count the failures of each item when that happens.
                failed = {}
                continue
            if self._record_start(project, purpose, w, name, tool, host_now, model, effort):
                print(f"{name}: started ({tool}{f', {model} {effort}' if model else ''})")
                started += 1
                free -= 1
                planning = planning or purpose == "plan"
        if started and not not_started:
            self._close_alert(no_start)  # each item that the board tried in this run has its agent

    def _may_start(self, project, purpose, kind, limited, unusable):
        """Whether an item of this purpose and kind of work may start now: its department has a place, and a tool
        that may do the work is below the ceiling."""
        if self._department_full(project, purpose):
            return False
        barred = self._barred(kind)
        if set(TOOLS) <= limited | barred:
            return False  # as at the ceiling: the item waits for a tool that may do this kind of work
        can_do = set(TOOLS) - barred - unusable
        # Each tool that can do this work is at the ceiling: the item waits, and it is no fault.
        return not (can_do and can_do <= limited)

    def _start_with_a_tool(self, project, purpose, w, name, kind, limited, unusable, failed):
        """Start the session with the first tool that starts it. Each tool that refuses is added to `failed`, with
        why. Returns (tool, model, effort), and (None, None, None) when no tool started the session."""
        repository, branch = self.target(project)
        barred = self._barred(kind)
        # A review is a second opinion from another tool than the build's.
        build_tool = None
        if purpose == "review":
            build_tool = next(s["tool"] for s in self.sessions(project)
                              if s["work_id"] == w["id"] and s["purpose"] == "build")
        prompt = self._prompt(project, purpose, w, name)
        while True:
            choice = self._pick_tool(project, limited | set(failed), kind, other_than=build_tool)
            if choice is None and build_tool not in limited | set(failed) | unusable | barred:
                choice = build_tool  # no other tool is free, so the review is a fresh session of the build's own tool
            if choice is None:
                return None, None, None
            try:
                model, effort = self._model(choice, kind)
                self.host.start(name, choice, prompt, repository, branch, model, effort)
            except HostError as exc:
                print(f"{name}: not started with {choice}: {exc}")
                failed[choice] = headline(str(exc))
                self._stop_leftover(name)  # a session of this name that stays on the host would refuse each later start
                continue
            # Another tool started the item, so the cause is in each tool that failed and not in the item or the host.
            for bad, why in failed.items():
                self._hold_tool(bad, f"{name} did not start ({why})")
            return choice, model, effort

    def _record_start(self, project, purpose, w, name, tool, host_now, model=None, effort=None):
        """Record the session that started. Returns False when its build item is no longer ready: the session stops."""
        session_row = ("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,since,started_at,updated_at,"
                       "model,effort) VALUES (?,?,?,?,?,'working',?,?,?,?,?)",
                       (project, w["id"], name, purpose, tool, host_now, _now(), _now(), model or "", effort or ""))
        if purpose != "build":
            with closing(self._db()) as db, db:
                db.execute(*session_row)
            return True
        try:
            # The session's row goes in with the move, so an item is never "In work" with no session on record.
            self._move_work(project, w["id"], "ready", "active", f"Build session {name} started ({tool})", also=session_row)
        except LedgerConflict as exc:
            print(f"{name}: stopped again: {exc}")
            self._stop_leftover(name)
            return False
        return True

    def _stop_ended_sessions(self, live):
        """Stop each session that still runs on the agent host after an earlier run ended it: its stop failed, and
        without this it would hold the container's memory for good. A session that the board has no record of is not
        the board's to stop."""
        with closing(self._db()) as db:
            ended = {r["name"] for r in db.execute(
                f"SELECT name FROM agent_sessions GROUP BY name HAVING sum(state IN {OPEN_STATES})=0")}
        for name in sorted(ended & set(live)):
            self._stop_leftover(name)

    def _stop_leftover(self, name):
        """End a session that the board does not keep. A stop that fails must not end the run: the next start of this
        name is refused while the session is there, and that start stops it again."""
        try:
            self.host.stop(name)
        except HostError as exc:
            print(f"{name}: not stopped: {exc}")

    def _fill_forms(self, project, s, report):
        """Fill in the board forms that came with a report (docs/autopilot-factory.md, sections 1 and 4).

        The session is the actor, and each form's key comes from the report's time, so a report read twice changes
        nothing. A proposal waits in Needs a look first, with the owner's action, until the owner approves or declines it: the
        agents never approve their own improvements.
        Returns one line per form, for the item page."""
        actor, parent = s["name"], s["work_id"]
        key = f"agent/{actor}/{report['at']}"
        lines = []

        def form(name, fill, *args):
            try:
                lines.append(f"- {name}: {fill(*args)}")
            except (ValueError, TypeError, KeyError, AttributeError) as exc:  # LedgerInvalid, LedgerConflict, bad shape
                lines.append(f"- {name}: not recorded ({headline(str(exc), 200)})")

        def new_item(i, item):
            return f"GF-{self._capture_form(project, actor, f'{key}/new/{i}', item['title'], item.get('detail', ''), 'Agent')}"

        def signal(signal):
            return f"GF-{self._capture_form(project, actor, f'{key}/signal', 'Signal: ' + signal['title'], signal['detail'], 'Flow signal')}"

        new_items = report.get("new_items")
        for i, item in enumerate(new_items if isinstance(new_items, list) else []):
            form("new item", new_item, i, item)
        if report.get("split"):
            form("split", self._split_item, project, actor, key, parent, report["split"])
        if report.get("schedule"):
            form("schedule", self._schedule_item, project, actor, key, parent, report["schedule"])
        if report.get("signal"):
            form("signal", signal, report["signal"])
        if report.get("proposal"):
            form("proposal", self._propose, project, actor, key, report["proposal"])
        return lines

    def _capture_form(self, project, actor, key, title, detail, source):
        """Capture a new item that a form of the session's report asks for, and return its ID. The owner of the
        project owns it, or the session when the project has no owner."""
        item = self.ledger.capture(project, actor, key, str(title)[:500], detail=str(detail)[:4000],
                                   source=f"{source} from {actor}", owner=self.settings(project)["owner"] or actor)
        return item["id"]

    def _split_item(self, project, actor, key, parent, titles):
        """Capture each part of a split as a new item that waits for the part before it."""
        workflow, children = Workflow(self.ledger), []
        # Check before any part is captured: a refused link would leave the parts as unlinked items.
        state = self.ledger.get_work(project, parent)["state"]
        if state not in SPLIT_STATES:
            raise LedgerConflict(f"GF-{parent} is {state}, and only an item in New requests or Ready takes parts; "
                                 "report the parts as new_items")
        # The item's own build does the first part, and the split lists the parts after it. Each part waits
        # for the one before it, so it is planned and built on the code that the part before it merged.
        before = parent
        for i, title in enumerate(titles):
            child = self._capture_form(project, actor, f"{key}/split/{i}", title,
                                       f"Part of GF-{parent}. It starts after GF-{before} is finished.", "Split")
            try:
                workflow.add_child(project, actor, f"{key}/child/{i}", parent, child, required=True,
                                   outcome=str(title)[:500])
            except LedgerConflict as exc:
                if "already part" not in str(exc):
                    raise
            self._add_blockers(project, child, [before])
            children.append(f"GF-{child}")
            before = child
        return ", ".join(children)

    def _schedule_item(self, project, actor, key, parent, days):
        version = self.ledger.work_dates(project).get(parent, {}).get("version", 0)
        self.ledger.schedule(project, actor, f"{key}/schedule", parent, version, days["start"], days["target"])
        return f"{days['start']} to {days['target']}"

    def _propose(self, project, actor, key, p):
        """Capture a process improvement, put it in Needs a look first, and ask the owner to approve or decline it. The detail ends with the
        line "Measure: <key>", which the Improvements page reads (improvement.measure_of)."""
        if p.get("measure") not in improvement.MEASURES:
            raise ValueError("the proposal needs a measure: " + ", ".join(improvement.MEASURES))
        detail = "\n\n".join([*(f"{f.capitalize()}: {p[f]}" for f in ("case", "hypothesis", "intervention")),
                               f"Measure: {p['measure']}"])
        work_id = self._capture_form(project, actor, f"{key}/proposal", "Improvement: " + p["question"], detail,
                                     "Improvement proposal")
        work = self.ledger.get_work(project, work_id)
        if work["state"] == "needs_triage":
            # No agent plans an item in Needs a look first, so nothing happens until the owner approves.
            self.ledger.transition(project, actor, f"{key}/proposal/park", work_id, work["version"], "discovery",
                                   reason="A process improvement waits for the owner's approval")
        # A run that stopped here reads the same report again: the item is a proposal then, and has no request yet.
        asked = any(a["work_id"] == work_id and a["kind"] == "agent" and a["state"] == "open"
                    for a in self.ledger.list_actions(project))
        if is_proposal(self.ledger.get_work(project, work_id)) and not asked:
            # In the order of the board's own requests: the decision, what each button does, the recommendation.
            # My actions shows the Approve and Decline buttons with it.
            question = p["question"].strip()
            end = "" if question.endswith((".", "?", "!")) else "."
            self._open_action(project, work_id, (
                f"Decide whether the factory changes how it works: {question}{end} When you press Approve: the "
                "agents plan this change and build it. When you press Decline: the proposal is closed and nothing "
                f"changes. The agent recommends Approve, and gives this case: {p['case']}"))
        return f"GF-{work_id}, waits for the owner's approval"

    # ---- records ----

    def _set(self, session_id, state, reason, since=None, waits=()):
        """Give a session its new state. `waits` are the items that it waits for from now on."""
        with closing(self._db()) as db, db:
            db.execute("UPDATE agent_sessions SET state=?,reason=?,since=COALESCE(?,since),updated_at=? WHERE id=?",
                       (state, reason, since, _now(), session_id))
            db.execute("DELETE FROM agent_waits WHERE session_id=?", (session_id,))  # each new state ends a wait
            db.executemany("INSERT INTO agent_waits VALUES (?,?)", [(session_id, item) for item in waits])

    def _open_action(self, project, work_id, body):
        """Replace the item's open agent action with this one, so the owner sees only the latest need and is pinged."""
        owner = self.settings(project)["owner"]
        if owner is None:
            return

        def apply(conn, now):
            self._finish_actions(conn, project, work_id, "Replaced by a newer update", now)
            action_id = conn.execute(
                "INSERT INTO actions(project,work_id,kind,owner,body,resume_when,due_at,state,version,created_at,updated_at) "
                "VALUES (?,?,'agent',?,?,?,NULL,'open',1,?,?)",
                (project, work_id, owner, body[:2000], "Answer on the item page", now, now)).lastrowid
            conn.execute("INSERT INTO outbox(action_id,project,created_at) VALUES (?,?,?)", (action_id, project, now))
            return work_id, {"action_id": action_id}

        self.ledger._command(project, ACTOR, f"autopilot/{uuid4().hex}", "agent_action", dict(id=work_id, body=body[:2000]), apply)

    def _close_action(self, project, work_id, evidence):
        if not any(a["work_id"] == work_id and a["kind"] == "agent" and a["state"] == "open"
                   for a in self.ledger.list_actions(project)):
            return

        def apply(conn, now):
            self._finish_actions(conn, project, work_id, evidence, now)
            return work_id, {}

        self.ledger._command(project, ACTOR, f"autopilot/{uuid4().hex}", "agent_action_done", dict(id=work_id, evidence=evidence), apply)

    @staticmethod
    def _finish_actions(conn, project, work_id, evidence, now):
        conn.execute("UPDATE outbox SET state='superseded' WHERE state='pending' AND action_id IN "
                     "(SELECT id FROM actions WHERE project=? AND work_id=? AND kind='agent' AND state='open')", (project, work_id))
        conn.execute("UPDATE actions SET state='done',evidence=?,updated_at=?,version=version+1 "
                     "WHERE project=? AND work_id=? AND kind='agent' AND state='open'", (evidence, now, project, work_id))

    def _move_work(self, project, work_id, before, after, reason, also=None):
        """Move an item from one state to another. `also` is one more statement (SQL, values) for the same transaction."""
        def apply(conn, now):
            if _row(conn, "work", project, work_id)["state"] != before:
                raise LedgerConflict(f"GF-{work_id} is no longer {before}")
            conn.execute("UPDATE work SET state=?,updated_at=?,version=version+1 WHERE project=? AND id=?",
                         (after, now, project, work_id))
            if also:
                conn.execute(*also)
            return work_id, {"state": after}

        self.ledger._command(project, ACTOR, f"autopilot/{uuid4().hex}", "autopilot_state",
                             dict(id=work_id, before=before, after=after, reason=reason), apply)


REPORTING = """Work on your own: the owner is not watching this session. Report to the Gemba board with the gemba plugin's
report tool (session {name}):
- question: only for a decision outside the planned scope: the roadmap and this item's plan do
  not answer it, and it changes the direction of the roadmap, that is, which main goal comes first (for example
  the refactor, or reliability and testing). Decide all other questions yourself, including scope, priority,
  design and technical choices, and say why in your report. The owner's reply arrives here as a message.
- blocked: you cannot go on without a step that only the owner can do (a repository setting, a sign-in, a sudo command,
  deleting data). Give the exact step.
- blocked with blocked_by: you cannot go on until other board items are merged. Give their numbers, for example
  blocked_by: [192] for GF-192. The owner gets no action. The board starts those items first and sends you a message
  when each one is done or closed. To find the item of a pull request, find its branch: grep -l <branch>
  ~/gemba-sessions/gf-*/branch prints the folder gf-N of item GF-N. Do not wait in another way for another session.
- blocked with wait_until: you cannot go on before a time, for example the end of a comment period. Give the time in
  UTC, for example wait_until: "2026-12-08T21:20:00Z", at most 30 days away. The owner gets no action. Your session holds
  no agent slot, and the board sends you a message at that time. For a command that runs longer than an hour, start
  it in the background with nohup and its output in a file, and report blocked with wait_until for its end.
- Never wait in the session with sleep or a loop: the session then holds an agent slot, and the board cannot tell it
  from a session that hangs.
- progress: short updates. A session that does not report for three hours gets a message from the board. When it
  then does not report within an hour, the board starts it again.
- done: {done}

You own the roadmap. Fill in the board's forms with any report, as an employee does:
- new_items: new work that you found outside this item. split: when this item is too large for one pull request,
  the parts after the first. This item's build does the first part only, so say in the plan's slice which part that
  is. Each part of the split becomes an item that starts after the part before it is finished.
- In a plan, start dependencies with "Waits for board items: GF-12." when this item needs other board items first.
  The build starts only after each named board item is finished. The board reads no GF number from other lines, so
  you can name other board items there as background.
- schedule: the start and target days of this item.
- signal: a problem in the factory's flow that keeps coming back.
- proposal: a change to the factory's process or to the Gemba board. The owner approves or declines it. Make your case:
  the problem, why it matters, the benefit, the cost and the risk. Name the one measure that the change must make
  lower: lead_time, rework, tokens or requests.

How the owner uses the board:
- With question, with blocked without blocked_by, and with a plan's product_question, fill in request. The board writes the owner's action from its five
  parts, and sends a request without this form back to you. decision: one sentence of 25 words or fewer, what the owner
  must decide or do. background: two or three sentences for a reader who does not remember this work: what the work
  is, what happened, and why you need the owner. Name each thing that you speak of: say which page and which button, and
  do not write "the mark" or "the step" before you said what it is. recommendation: what you recommend, and why.
  mark_done: what you do when the owner presses Mark done and writes no reply. reply: what the owner can write in a reply, and
  what you do then. The rule of everyday words below applies to these five parts.
- The item page shows the first paragraph of your summary, and folds the rest.
- Make the first paragraph short: at most 80 words. Its first sentence is the exact step for the owner: what to reply,
  and what you do next. For example: "Reply A to keep the old setting for the people who use it, or B to remove
  it; I then build that choice." When the owner has no step, start with "No step for you:" and what you do next. Then
  give your recommendation and why, in one or two sentences.
- Write that first paragraph in everyday words, with no technical language at all. A person
  who does not write software must understand it. Use no names of code, files, branches, checks or tools, no item
  or pull request numbers and no abbreviations. Say what changes for a person who uses the product, not how it is built.
  For a step that only the owner can do, say in everyday words what the step is for; put the exact clicks or the
  exact command in the details.
- After a blank line, give the details: what the item is, what you found, each option and its result, the commits
  and the tests. Technical words belong here.
- The owner answers with "Reply to the session" on the item page. Do not send the owner to the item's forms. The reply reaches
  you only as a message and does not change the board; your next report does. So act on the reply, then report
  again (for a plan: done, with the updated plan and an empty product_question).
- Before you report question or blocked, do every step that you can do yourself: run the checks, read the logs,
  comment, approve a workflow run, run the command."""


def reached(waits_for, items):
    """The items, and each item that one of them waits for, directly or through other items. `waits_for` is
    {item: [item, ...]}."""
    to_visit, seen = list(items), set()
    while to_visit:
        item = to_visit.pop()
        if item not in seen:
            seen.add(item)
            to_visit += waits_for.get(item, [])
    return seen


def model_limit(screen, now):
    """The (model, reset time) of the last MODEL_LIMIT line in the end of a session's screen, or None. The model has
    the name that the tool takes, such as "fable". `now` and the reset time are Unix times."""
    found = MODEL_LIMIT.findall("\n".join(screen.splitlines()[-20:]))
    if not found:
        return None
    model, month, day, hour, minute, half = found[-1]
    today = datetime.fromtimestamp(now, timezone.utc)
    hour = int(hour) % 12 + (12 if half == "pm" else 0)
    if month:
        reset = datetime.strptime(f"{today.year} {month} {day} {hour} {minute or 0}", "%Y %b %d %H %M")
        reset = reset.replace(tzinfo=timezone.utc)
        if reset < today - timedelta(days=1):  # "Jan 2" seen on 31 December
            reset = reset.replace(year=today.year + 1)
    else:
        reset = today.replace(hour=hour, minute=int(minute or 0), second=0, microsecond=0)
        if reset <= today:
            reset += timedelta(days=1)
    return model.lower(), reset.timestamp()


def headline(text, limit=150):
    """The first sentence of a text, for one My actions line; the item page shows the full text."""
    first = re.split(r"(?<=[.?!])\s", text.strip(), maxsplit=1)[0]
    return first if len(first) <= limit else first[:limit - 1].rstrip() + "…"


# GitHub refusals to put a pull request in the merge queue that the build can correct, and the reason the build gets.
# The rules of dev ask that each review conversation is resolved, also the notes of the code scan.
BUILD_CAN_FIX = {"Pull request is in draft": "it is a draft",
                 "A conversation must be resolved": "a review conversation is not resolved"}


def _merge_problem(pr, branch):
    """Why a published pull request that is not in the merge queue cannot merge, or None when nothing stops it yet."""
    if pr["state"] == "CLOSED":
        return "it was closed without a merge"
    if pr["checks"] in ("FAILURE", "ERROR"):
        return "a check failed"
    if pr["mergeable"] == "CONFLICTING":
        return f"it conflicts with {branch}"
    return None


def wait_until(report, host_now):
    """The time in a blocked report's wait_until, in seconds since 1970, when it is at most WAIT_DAYS (and an hour for
    the clocks) away. A time that has passed is kept: the board wakes the session in the next minute."""
    until = report.get("wait_until")
    if type(until) in (int, float) and until <= host_now + WAIT_DAYS * 86400 + 3600:
        return until
    return None


def utc_minute(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%d %H:%M")


def request_fault(request):
    """Why the board cannot give this request of an agent to the owner, or None when it has the board's form."""
    if not (isinstance(request, dict) and all(isinstance(request.get(f), str) and request[f].strip() for f in REQUEST_FIELDS)):
        return "it has no request with text for: " + ", ".join(REQUEST_FIELDS)
    decision = request["decision"].strip()
    if re.search(r"[.?!]\s", decision) or decision[-1] not in ".?" or len(decision.split()) > DECISION_WORDS:
        return f"the decision is not one sentence of {DECISION_WORDS} words or fewer that ends with a period or a question mark"
    technical = [f for f in REQUEST_FIELDS if TECHNICAL.search(request[f])]
    if technical:
        return "these parts of the request have technical language: " + ", ".join(technical)
    return None


def no_wait_note(blocked_by):
    """NO_WAIT for the items of a report's blocked_by, or no text when the report named none."""
    items = [f"GF-{b}" for b in blocked_by if type(b) is int] if isinstance(blocked_by, list) else []
    return NO_WAIT.format(items=", ".join(items)) if items else ""


def request_text(request):
    """The owner's action for an agent's request, one part on each line. The first line is the decision."""
    decision, background, recommendation, mark_done, reply = (" ".join(request[f].split()) for f in REQUEST_FIELDS)
    return (f"{decision}\n{background}\nRecommended: {recommendation}\n"
            f"If you press Mark done: {mark_done}\nIf you send a reply: {reply}")


def _plan_lines(plan):
    return "\n".join(f"- {f.replace('_', ' ')}: {str(plan.get(f, ''))[:2000]}" for f in PLAN_FIELDS)


def plan_text(plan):
    """A reported plan as the item page shows it."""
    head = "\n".join(f"{f.replace('_', ' ').capitalize()}: {plan.get(f, '')}"
                     for f in ("recommendation", "repository", "product_question", "acceptance", "size"))
    return f"{head}\nPlan:\n{_plan_lines(plan)}"


def plan_prompt(work, name, repository, written=()):
    """`written` holds the messages that people wrote on the item, such as a change that the owner wants with an approval."""
    messages = "".join(f"\n\n{m['speaker']} wrote on this item: {m['body']}" for m in written)
    return f"""Gemba work item GF-{work['id']} is waiting in triage: {work['title']}

{work['detail']}{messages}

Investigate it read-only: read the code, history, issues and documents it touches. Change no files and make no commits.
Then report done with the plan argument filled in: your recommendation, the repository the work belongs in (this
worktree is {repository}), acceptance criteria a reviewer can check on the branch before it is published, every plan field,
and product_question. For a duplicate, give duplicate_of: the number n of the board item GF-n it repeats.

Give size, the size of the build: small, normal or large. The board gives a small build to a small model that costs
little, and a large build to a powerful model. small: the plan tells exactly what to do, and the build needs no
design decision. Examples are a change in one place, and commands to run with their output to read in a search for a
fault. For a small build, write each step in the plan field slice. large: many parts must agree, or the build needs
design decisions. normal: each other build. When you are not sure, give the larger size.

When product_question is empty, the board applies your recommendation itself. Ready: a build session
carries it out, a review session checks it, and the board opens its pull request. Deferred, declined, duplicate or
already done: the item leaves triage with your summary as the reason. Otherwise the owner decides.
The board sets no item aside without a next step, so each recommendation must keep the item in a process:
- Deferred needs until: the day the board sends the item back to New requests, YYYY-MM-DD, at most 90 days away.
- Work that waits for other board items: report blocked with blocked_by, not deferred. The item comes back by itself
  when they finish. An item that only groups other items waits for its parts in the same way.
- A build that must wait for a time, for example the end of a comment period: the plan tells the build to report
  blocked with wait_until at that time. A plan never tells a session to wait with sleep. When no work of the item
  can start before a day, defer the item with until.
- A step that only the owner can do: report blocked with request, the text of the owner's action. It shows in My actions.
- Work for another repository: recommend ready and name that repository in repository. The board moves the item to
  the project of that repository, or asks the owner to add one.
When no work is left in {repository}, recommend already_done. Put in product_question only a decision outside the
planned scope that changes the direction of the roadmap: which main goal comes first. With a product_question, fill in
request also: the board writes the owner's action from it.
All other decisions are yours, including the item's scope and priority, and whether to defer it (with a date) or
decline it. Make them in the plan and say why.

{REPORTING.format(name=name, done="the investigation is finished; include plan, and explain your reasoning in the summary.")}
"""


def build_prompt(ledger, project, work, name, repository, branch):
    return f"""Gemba work item GF-{work['id']}: {work['title']}

{work['detail']}

Acceptance criteria:
{work['acceptance']}

Approved plan:
{_plan_lines(ledger.plan(project, work["id"]) or {})}

Do this work item on your branch, {name}: make the change, run the tests and checks that cover it, and commit
there. When you report done, a review session with the other tool checks your branch against the acceptance criteria;
its findings arrive here as a message. Once it approves, the board pushes the branch and opens a pull request against
{branch} on {repository}. Do not push or open a pull request yourself.

Before you report done, write the pull request in ~/gemba-sessions/{name}/pr.md: the title on the first line, a blank
line, then the description for the repository's readers: what changed, why, and how it was tested. The title is
type(scope): summary, for example fix(proxy): stop the retry loop; the board refuses another form, and names the
published branch from it, for example fix/proxy-stop-the-retry-loop. Keep it current when
you make changes. Commits and pull request text credit no AI: no Co-authored-by line and no "Generated with" line;
the board refuses to publish a branch that has one. Keep private hostnames, addresses and paths out of both.

{REPORTING.format(name=name, done="the work is finished and committed. The summary lists the commits, the tests you ran with their results, and what you did not check. Include goal: reached, or not reached when the work must merge but its result shows that the goal of the item is not reached (for example a gate that measured a failure). A check, a review or the merge queue that stops the merge is not a reason for not reached: the board sends the pull request back to you.")}
"""


def pr_review_prompt(work, name, branch):
    return f"""Gemba work item GF-{work['id']}: {work['title']}

{work['detail']}

Review this pull request as the repository's maintainer, as "Maintainer work" in your instructions says: read the
change and its discussion, check it, then approve it, ask for changes, or close it with a kind, clear reason. Do not
merge it and do not put it in a merge queue: when you report done with verdict approve, the board merges the commit
that you reviewed into {branch}. Write every comment in the owner's voice ("The owner's voice" in your instructions). This
worktree is a checkout of {branch}: make no commits, and do not push to the contributor's branch.

{REPORTING.format(name=name, done="your review is on the pull request. The summary says what you decided and why, and gives the link to your review or comment. Include verdict: approve when the pull request must merge, changes when it must not. Include goal: reached, or not reached when the work must merge but its result shows that the goal of the item is not reached (for example a gate that measured a failure). A check, a review or the merge queue that stops the merge is not a reason for not reached.")}
"""


def review_prompt(ledger, project, work, name, build, branch, earlier=()):
    # Each review reads the findings of the reviews before it, so it does not ask for the opposite change.
    earlier_findings = "".join(
        f"\nEarlier review {number} asked for these changes:\n{report[:2000]}\n" for number, report in enumerate(earlier, 1))
    if earlier:
        # Without this limit a large item does not end: each full review finds new small faults.
        earlier_findings += ("\nFirst check that each of these changes is made. Do not ask for a change that is "
                             "opposite to an earlier review. This work was reviewed in full before: check the "
                             "corrections and the code that they changed, and do not review the other code again.\n")
    return f"""Review Gemba work item GF-{work['id']}: {work['title']}

{work['detail']}

A {build['tool']} build session did this item on branch {build['name']}; this checkout is that branch as it is now.

Acceptance criteria:
{work['acceptance']}

Approved plan:
{_plan_lines(ledger.plan(project, work["id"]) or {})}

The build session's report:
{build['report']}

Check the work against the acceptance criteria and the plan: read the commits (git log origin/{branch}..HEAD) and their
diffs, run the tests and checks that cover them, and look for bugs, missing parts and changes outside the plan.
Change no files and make no commits.
{earlier_findings}
Find all faults in this one review. Complete the full check before you report, and do not stop at the first findings:
the build session corrects only what you list, and a later review checks only the corrections.

Return the work (verdict changes) only for a fault that holds the item: an acceptance criterion is not met, a test
fails, a result is wrong, data is lost or the change is not safe. A smaller fault, such as a rare edge case or a
better form, does not hold the item: report it in new_items, and it becomes its own item. Report done with verdict
approve when no fault holds the item. Approval publishes the branch as a pull request with the text in ~/gemba-sessions/{build['name']}/pr.md,
so check that text too. A criterion that only the open pull request can show, such as its GitHub checks, is not a
reason for changes: name it in the summary as a check for the pull request. When the build session's report names an open review
conversation of its pull request as wrong, check the note: resolve the conversation on GitHub when you agree, and ask
for the fix when you do not. With changes, the summary is the list of findings the build session must fix, each specific
enough to act on.

{REPORTING.format(name=name, done="the review is finished; include verdict.")}
"""


def agent_host(ledger, data):
    """The machine that runs the agent sessions: the node with the role "agents", or the board's own machine."""
    with closing(ledger._connect()) as db:
        return Host(nodes.agent_command(db, data))


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run one autopilot step: follow, message and start factory sessions")
    parser.add_argument("--tick", action="store_true", required=True)
    parser.parse_args(argv)
    data = os.environ.get("GEMBA_DATA")
    path = Path(data) / "work.sqlite" if data else None
    if path is None or path.is_symlink() or not path.is_file():
        parser.error("Supply an existing active V2 ledger")
    ledger = Ledger(path)
    try:
        Autopilot(ledger, agent_host(ledger, Path(data)), qa_lead=True).tick()
    except HostError as exc:
        raise SystemExit(f"Autopilot could not reach the machine that runs the agents: {exc}")


if __name__ == "__main__":
    # python -m runs this file as __main__, and factory_qa imports gemba.agents.autopilot: a second copy with its own
    # HostError class. Run the package's copy, so that each module raises and catches the same classes.
    from gemba.agents import autopilot
    autopilot.main()
