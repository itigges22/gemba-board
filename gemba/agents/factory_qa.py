"""The factory QA lead: one agent session that is always on and keeps the factory's flow smooth.

Each minute the autopilot's tick calls tick() here. It does four things:
- It keeps the session factory-qa running on the agent container. A session that ended starts again.
- It finds the conditions that stop the flow (a session that is quiet for hours, a stalled session, a session that
  waits long for the owner, an open factory alert, free places with no item to start) and tells the lead about each new
  one. The lead finds the cause and repairs it with a pull request to the board's own repository (the lead's brief:
  gemba/agents/agent_host/factory-qa.md). The lead can end an item's wait for another item, and the record of each wait
  that it checked goes to the Alerts page.
- It gives each agent request for the owner to the lead first. The lead answers it, or gives it to the owner. A request that
  the lead does not answer in 2 hours goes to the owner, so no request waits for the lead.
- Once each day it asks the lead for a short summary, which the Flow page shows.
- It records the lead's improvement proposals, which the owner approves or declines on My actions.
- It records what the lead works on now and what it does for each factory alert. The Alerts page shows it ("I need something so I know what the Factory QA is doing at all times").

The lead is not a work item. It has no row in agent_sessions, so it holds no work slot and the autopilot's other
steps do not see it. The lead reports with the report tool (gemba_plugin.py), and the board reads its reports with
gemba-session report-log.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import time

# autopilot.py imports this module too. The names of autopilot are read only when a function here runs.
from gemba.agents import autopilot

NAME = "factory-qa"
REPOSITORY = "itigges22/gemba-board"  # the board's own repository: the lead repairs the board
BRANCH = "main"
RESTART_SECONDS = 5 * 60  # a session that exits at once starts again after this time, not each minute
REMIND_SECONDS = 6 * 3600  # the lead gets the open conditions again after this time
FORWARD_SECONDS = 2 * 3600  # a request that the lead does not answer in this time goes to the owner
QUIET_SECONDS = 6 * 3600  # a working session with no report and no new state for this time is a condition
WAIT_SECONDS = 24 * 3600  # a session that waits for the owner for this time is a condition
DELIVERY_GOAL = 20  # items delivered per day ("20-30 in a day was a possibility")
SLOW_SHARE = 0.5  # fewer deliveries than this share of the goal in the last 24 hours is a condition
KEEP_WAITS = 200  # rows of qa_waits
BOARD_STEP_SECONDS = 3600  # a wait for the board's own step (review, checks, merge queue) counts after this time
SUMMARY_HOUR = 12  # UTC; 07:00 in the owner's time zone
LONGEST_MESSAGE = 15000  # bytes; gemba-session send keeps the first 16384. Requests that do not fit go next minute
DOWN, NOTE = f"{NAME}/down", f"{NAME}/note"  # the keys of the lead's alerts

SCHEMA = """
CREATE TABLE IF NOT EXISTS qa_lead(
  id INTEGER PRIMARY KEY CHECK(id = 1), started_at REAL NOT NULL DEFAULT 0, report_at REAL NOT NULL DEFAULT 0,
  told TEXT NOT NULL DEFAULT '[]', told_at REAL NOT NULL DEFAULT 0, summary_day TEXT NOT NULL DEFAULT '',
  active_at REAL NOT NULL DEFAULT 0);  -- active_at: the lead's last screen change in the board's time, 0 when it does not run
-- An agent's request for the owner that went to the lead first. outcome is NULL while the lead has not answered it.
CREATE TABLE IF NOT EXISTS qa_requests(
  id INTEGER PRIMARY KEY, project TEXT NOT NULL, work_id INTEGER NOT NULL, session_id INTEGER NOT NULL,
  text TEXT NOT NULL, asked_at REAL NOT NULL, sent INTEGER NOT NULL DEFAULT 0, outcome TEXT, done_at REAL);
CREATE TABLE IF NOT EXISTS qa_summaries(day TEXT PRIMARY KEY, text TEXT NOT NULL, at REAL NOT NULL);
-- What the lead works on, for the Alerts page: the key 'now' holds the summary of its latest report, and the key
-- 'alert/<id>' holds what it does to repair that factory alert.
CREATE TABLE IF NOT EXISTS qa_work(key TEXT PRIMARY KEY, text TEXT NOT NULL, at REAL NOT NULL);
-- The short record of each wait that the lead checked and what it did, for the Alerts page. The newest KEEP_WAITS stay.
CREATE TABLE IF NOT EXISTS qa_waits(at REAL NOT NULL, work_id INTEGER NOT NULL, wait TEXT NOT NULL, action TEXT NOT NULL);
"""

CONDITIONS = ("The board found these conditions in the factory's flow. Find the cause of each one and repair it, as "
              "your brief says:")
REQUEST = ("Request {id}: the session {name} ({project}, item GF-{work_id}) asks the owner this. Its reports and its screen "
           "are in ~/gemba-sessions/{name}/. Answer it yourself with the report tool (answers: [{{\"request\": {id}, "
           "\"reply\": \"your answer\"}}]). Give it to the owner (answers: [{{\"request\": {id}, \"to_owner\": true}}]) only "
           "when it truly needs the owner. When you do not answer in 2 hours, the board gives it to the owner.\n{text}")
SUMMARY = ("Write today's summary for the owner now: report with daily_summary, as your brief says. The Flow page shows it "
           "until tomorrow's summary.")
NO_NEWS = "No condition and no request is open now. The board sends you a message when there is one."


def take_request(ap, project, session, text, host_now):
    """Give an agent's request for the owner to the lead first. The next tick() sends it. A new request of the session
    replaces its open one, so a late answer never goes to the wrong question."""
    with closing(ap._db()) as db, db:
        db.execute("UPDATE qa_requests SET outcome='Replaced by a newer request', done_at=? "
                   "WHERE session_id=? AND outcome IS NULL", (host_now, session["id"]))
        db.execute("INSERT INTO qa_requests(project,work_id,session_id,text,asked_at) VALUES (?,?,?,?,?)",
                   (project, session["work_id"], session["id"], text, host_now))


def tick(ap, live, host_now):
    with closing(ap._db()) as db, db:  # here and not in SCHEMA: a board that only opens its pages writes no row
        db.execute("INSERT OR IGNORE INTO qa_lead(id) VALUES (1)")
        # The Alerts page shows from this time whether the lead works now or waits for a message. The container's
        # clock can differ from the board's, so the time is kept as the board's time.
        db.execute("UPDATE qa_lead SET active_at=?", (time.time() - (host_now - live[NAME]) if NAME in live else 0,))
    _read_reports(ap, live, host_now)
    _forward_unanswered(ap, host_now)
    with closing(ap._db()) as db:
        lead = db.execute("SELECT * FROM qa_lead").fetchone()
        requests = db.execute("SELECT q.*, s.name FROM qa_requests q JOIN agent_sessions s ON s.id=q.session_id "
                              "WHERE q.outcome IS NULL ORDER BY q.id").fetchall()
    start = NAME not in live
    if start and host_now - lead["started_at"] < RESTART_SECONDS:
        return
    conditions = _conditions(ap, host_now)
    keys, told = {key for key, _ in conditions}, set(json.loads(lead["told"]))
    tell_conditions = bool(conditions) and (start or bool(keys - told) or host_now - lead["told_at"] >= REMIND_SECONDS)
    if not start:
        requests = [r for r in requests if not r["sent"]]  # a new session gets each open request again
    day = time.strftime("%Y-%m-%d", time.gmtime(host_now))
    ask_summary = time.gmtime(host_now).tm_hour >= SUMMARY_HOUR and lead["summary_day"] != day
    parts = []
    if tell_conditions:
        block = "\n".join([CONDITIONS, *(f"- {line}" for _, line in conditions)])
        parts.append(block.encode()[:LONGEST_MESSAGE // 2].decode(errors="ignore"))  # the lead reads the rest itself
    if ask_summary:
        parts.append("\n".join([SUMMARY, *_delivery_lines(ap, host_now)]))
    sent = []
    for r in requests:
        text = REQUEST.format(**r)
        if len("\n\n".join([*parts, text]).encode()) > LONGEST_MESSAGE:
            break
        parts.append(text)
        sent.append(r)
    try:
        if start:
            # The first usable tool in the order of autopilot.TOOLS: Claude Code when the machine has it.
            tool = next((t for t in autopilot.TOOLS if t not in ap._unusable()), None)
            if tool is None:
                raise autopilot.HostError("no agent tool is installed and signed in")
            ap.host.start(NAME, tool, "\n\n".join(parts) or NO_NEWS, REPOSITORY, BRANCH)
        elif parts:
            ap.host.send(NAME, "\n\n".join(parts))
    except autopilot.HostError as exc:
        ap._open_alert(DOWN, f"The factory QA lead could not start or get a message: {exc}. The board tries again "
                             "each 5 minutes, and agent requests go to you after 2 hours. This alert closes by itself "
                             "when the lead runs.")
        if start:
            with closing(ap._db()) as db, db:
                db.execute("UPDATE qa_lead SET started_at=?", (host_now,))
        return
    ap._close_alert(DOWN)
    with closing(ap._db()) as db, db:
        if start:
            db.execute("UPDATE qa_lead SET started_at=?", (host_now,))
        if tell_conditions:
            db.execute("UPDATE qa_lead SET told=?, told_at=?", (json.dumps(sorted(keys)), host_now))
        else:  # a condition that ended and comes back later is new again
            db.execute("UPDATE qa_lead SET told=?", (json.dumps(sorted(told & keys)),))
        db.executemany("UPDATE qa_requests SET sent=1 WHERE id=?", [(r["id"],) for r in sent])
        if ask_summary:
            db.execute("UPDATE qa_lead SET summary_day=?", (day,))


def _conditions(ap, host_now):
    """(key, line) for each condition that stops the flow now. The key stays the same while the condition lasts."""
    with closing(ap._db()) as db:
        sessions = db.execute(f"SELECT * FROM agent_sessions WHERE state IN {autopilot.OPEN_STATES} ORDER BY id").fetchall()
    found = []
    for s in sessions:
        where = f"{s['project']}, item GF-{s['work_id']}, session {s['name']} on {s['tool']}"
        hours = int((host_now - max(s["since"], s["report_at"])) // 3600)
        if s["state"] == "working" and hours * 3600 >= QUIET_SECONDS:
            found.append((f"quiet/{s['name']}", f"{where}: works for {hours} hours with no report and no new state."))
        elif s["reason"] == autopilot.STALLED:
            found.append((f"stalled/{s['name']}", f"{where}: stopped before it finished. The board starts it again "
                                                  "each 30 minutes."))
        elif s["state"] == "needs_you" and hours * 3600 >= WAIT_SECONDS:
            found.append((f"waits/{s['name']}", f"{where}: waits for the owner for {hours} hours."))
    # Free places and no item that the board may start: each item waits, for a date, another item, the graphics card
    # or a plan gate. Each wait can be right, but the lead must check them, because the factory must not stand idle
    # ("Do not let a wait leave the factory idle"). The key has no time: sessions that wake for a
    # time and wait again do not make the condition new again.
    with closing(ap._db()) as db:
        projects = [r["project"] for r in db.execute("SELECT project FROM autopilot_settings WHERE enabled=1")]
    # With no item that waits, the factory has no more work: that is not a blocked factory.
    for project in projects:
        free = ap._free(project)
        waits = _wait_lines(ap, project) if free > 0 and not ap.queue(project) else []
        if waits:
            found.append((f"blocked/{project}",
                          f"{project}: {free} free places for agents, and no item that the board may start. Check "
                          "each wait. Where the work does not need the result of the wait, end it with the report "
                          "field waits, so that the board starts the next item in roadmap order. The waits, in "
                          "roadmap order:\n" + "\n".join(waits)))
    # Too few deliveries: told one time each UTC day, so that the lead finds the cause before the day is lost.
    day = time.strftime("%Y-%m-%d", time.gmtime(host_now))
    for project in projects:
        done = len(_delivered(ap, project, host_now)[-1])
        if done < DELIVERY_GOAL * SLOW_SHARE:
            found.append((f"slow/{project}/{day}",
                          f"{project}: items delivered in the last 24 hours: {done}. The goal is {DELIVERY_GOAL} "
                          f"each day. Find what slows the flow and repair it. When the cause is not "
                          "in your hands, tell the owner why in owner_note, and when the flow gets faster again."))
    for alert in ap.alerts():
        if alert["closed_at"] is None and not alert["key"].startswith(NAME + "/"):
            found.append((f"alert/{alert['id']}",
                          f"Factory alert {alert['id']}, open since {alert['opened_at']}: {alert['text']}"))
    return found


def _delivered(ap, project, host_now):
    """The items delivered in each of the last 7 periods of 24 hours before host_now, the oldest first."""
    from gemba.measures import factory_measures
    now = datetime.fromtimestamp(host_now, timezone.utc)
    moves = ap.factory_rows(project)["moves"]
    return [factory_measures.deliveries(moves, now - timedelta(days=n + 1), now - timedelta(days=n))
            for n in reversed(range(7))]


def _delivery_lines(ap, host_now):
    """The deliveries of each project with the autopilot on, for the daily summary."""
    with closing(ap._db()) as db:
        projects = [r["project"] for r in db.execute("SELECT project FROM autopilot_settings WHERE enabled=1")]
    return [f"{project}: items delivered in each of the last 7 days, the oldest first: "
            f"{', '.join(str(len(day)) for day in _delivered(ap, project, host_now))}. The goal is {DELIVERY_GOAL} "
            "each day." for project in projects]


def _read_reports(ap, live, host_now):
    """Act on each new report of the lead: its answers, its new items, its improvement proposal, its note for the
    owner, the waits that it checked or ended, what it works on and its daily summary."""
    with closing(ap._db()) as db:
        last = db.execute("SELECT report_at FROM qa_lead").fetchone()["report_at"]
    try:
        reports = ap.host.report_log(NAME)
    except autopilot.HostError as exc:
        print(f"{NAME}: reports not read: {exc}")
        return
    for report in reports:
        at = report.get("at")
        if not isinstance(at, (int, float)) or at <= last:
            continue
        # Each step can run again when a later step fails, so report_at moves on only at the end.
        for answer in report.get("answers") or []:
            _answer(ap, answer)
        for i, item in enumerate(report.get("new_items") or []):
            _new_item(ap, at, i, item)
        if isinstance(report.get("proposal"), dict):
            _propose(ap, report["proposal"], at)
        if "owner_note" in report:  # one note at a time: a new note replaces the old one, and an empty note ends it
            ap._close_alert(NOTE)
            if str(report["owner_note"]).strip():
                ap._open_alert(NOTE, "From the factory QA lead: " + str(report["owner_note"])[:2000])
        waits = [_record_wait(ap, wait, live, host_now) for wait in report.get("waits") or []]
        with closing(ap._db()) as db, db:
            db.executemany("INSERT INTO qa_waits(at,work_id,wait,action) VALUES (?,?,?,?)",
                           [(at, *wait) for wait in waits])
            db.execute("DELETE FROM qa_waits WHERE rowid NOT IN (SELECT rowid FROM qa_waits ORDER BY at DESC LIMIT ?)",
                       (KEEP_WAITS,))
            if str(report.get("summary") or "").strip():
                db.execute("INSERT OR REPLACE INTO qa_work(key,text,at) VALUES ('now',?,?)",
                           (str(report["summary"])[:2000], at))
            for work in report.get("alert_work") or []:  # the report tool checked the form (gemba_plugin.py)
                db.execute("INSERT OR REPLACE INTO qa_work(key,text,at) VALUES (?,?,?)",
                           (f"alert/{work['alert']}", str(work["doing"])[:1000], at))
            if report.get("daily_summary"):
                db.execute("INSERT OR REPLACE INTO qa_summaries(day,text,at) VALUES (?,?,?)",
                           (time.strftime("%Y-%m-%d", time.gmtime(at)), str(report["daily_summary"])[:8000], at))
            db.execute("UPDATE qa_lead SET report_at=?", (at,))


def _record_wait(ap, wait, live, host_now):
    """(item, wait, action) for one entry of the lead's waits. With end true, the board ends the item's wait first
    (autopilot.end_wait), and the action tells what the board did. The report tool checked the form (gemba_plugin.py)."""
    action = str(wait["action"])[:500]
    if wait.get("end") is True:
        with closing(ap._db()) as db:
            row = db.execute("SELECT project FROM work WHERE id=?", (wait["item"],)).fetchone()
        ended = ap.end_wait(row["project"], wait["item"], action, live, host_now) if row else "no such item"
        action = f"{action} Board: {ended}"
    return wait["item"], str(wait["wait"])[:500], action


def _wait_lines(ap, project):
    """One line for each open item that waits, in roadmap order. The items that wait only for a plan gate share one
    line: the lead does not end that wait."""
    work = sorted(ap.ledger.list_work(project), key=autopilot.plan_order(ap.ledger.work_dates(project)))
    states = {w["id"]: w["state"] for w in work}
    gated = autopilot.plan_gated(work)
    with closing(ap._db()) as db:
        blockers = db.execute("SELECT work_id,blocker FROM work_blockers WHERE project=? ORDER BY blocker",
                              (project,)).fetchall()
    sessions = ap.sessions(project)  # the open ones
    lines, gate_only = [], []
    for w in work:
        if w["state"] not in autopilot.UNFINISHED:
            continue
        mine = [s for s in sessions if s["work_id"] == w["id"]]
        waits = _item_waits(w, mine, [r["blocker"] for r in blockers if r["work_id"] == w["id"]], states)
        if not waits and not mine and w["state"] == "active" and w["id"] not in gated:
            waits = ["no session works on it, and the board does not start it"]
        if waits:
            lines.append(f"GF-{w['id']} {w['title'][:80]}: " + "; ".join(waits)
                         + ("; and a plan gate" if w["id"] in gated else ""))
        elif w["id"] in gated:
            gate_only.append(f"GF-{w['id']}")
    if gate_only:
        lines.append(f"{len(gate_only)} items wait only for a plan gate, which stays: " + ", ".join(gate_only[:20])
                     + (", ..." if len(gate_only) > 20 else ""))
    return lines


def _item_waits(item, sessions, blockers, states):
    """What one open item waits for: its sessions that wait, and the unfinished items that it waits for. An item that
    an agent works on, for example its review, waits for nothing."""
    if any(s["state"] == "working" for s in sessions):
        return []
    waits = [f"session {s['name']}: {s['reason'][:120] or s['state']}" for s in sessions if not _board_step(s)]
    return waits + [f"waits for GF-{b} ({states[b].replace('_', ' ')})" for b in blockers
                    if states.get(b) in autopilot.UNFINISHED]


def _board_step(session):
    """True when a finished session waits for a step that the board does by itself, for less than an hour. After that
    hour, the step may have no end, for example a check that never runs, so the lead must see it."""
    board_steps = (autopilot.TO_REVIEW, autopilot.NOT_PUBLISHED, autopilot.MERGING, autopilot.CHECKS_STARTED_AGAIN,
                   autopilot.QUEUED)
    since = datetime.fromisoformat(session["updated_at"].replace("Z", "+00:00")).timestamp()  # as in autopilot.py
    return session["reason"] in board_steps and time.time() - since < BOARD_STEP_SECONDS


def _new_item(ap, at, i, item):
    """Capture new work that the lead found, so that the factory plans it like any other item. The key comes from the
    report's time and the item's place in it, so a report read twice adds one item."""
    title = item.get("title") if isinstance(item, dict) else None
    if not isinstance(title, str) or not title.strip():
        print(f"{NAME}: new item not recorded: it has no title")
        return
    project = _new_item_project(ap, item)
    if project is None:
        return
    try:
        work_id = ap._capture_form(project, NAME, f"{NAME}/{at}/new/{i}", title, item.get("detail", ""), "Agent")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:  # LedgerInvalid, LedgerConflict, bad shape
        print(f"{NAME}: new item not recorded: {exc}")
        return
    print(f"{NAME}: new item GF-{work_id} recorded")


def _new_item_project(ap, item):
    """The project for a new item that the lead reports: the project that the item names, or the only project that
    the board has. None when the board cannot tell, and the item is not recorded."""
    with closing(ap._db()) as db:
        projects = [r["project"] for r in db.execute("SELECT project FROM autopilot_settings WHERE enabled=1")]
        if not projects:  # the ledger keeps the work that the owner planned while the autopilot is off
            projects = [r["project"] for r in db.execute("SELECT project FROM autopilot_settings")]
    named = item.get("project")
    named = named.strip() if isinstance(named, str) and named.strip() else None
    project = projects[0] if named is None and len(projects) == 1 else named
    if project in projects:
        return project
    print(f"{NAME}: new item not recorded: name one of the projects with the autopilot on: {', '.join(projects)}")
    return None


def _propose(ap, proposal, at):
    """Record the lead's improvement proposal in the project whose flow it speeds up. The key comes from the report's
    time, so a report read twice records one proposal."""
    with closing(ap._db()) as db:
        projects = [r["project"] for r in db.execute("SELECT project FROM autopilot_settings WHERE enabled=1")]
    project = projects[0] if len(projects) == 1 else proposal.get("project")
    if project not in projects:
        print(f"{NAME}: proposal not recorded: name one of the projects with the autopilot on: {', '.join(projects)}")
        return
    try:
        print(f"{NAME}: proposal {ap._propose(project, NAME, f'{NAME}/{at}', proposal)}")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:  # LedgerInvalid, LedgerConflict, bad shape
        print(f"{NAME}: proposal not recorded: {exc}")


def _answer(ap, answer):
    """Carry out the lead's answer to one request: a reply to the agent, or the request on the owner's My actions."""
    with closing(ap._db()) as db:
        r = db.execute("SELECT q.*, s.state FROM qa_requests q JOIN agent_sessions s ON s.id=q.session_id "
                       "WHERE q.id=? AND q.outcome IS NULL", (answer.get("request"),)).fetchone()
    reply = str(answer.get("reply", "")).strip()[:16384]
    if r is None or not (answer.get("to_owner") is True or reply):
        return  # answered before, replaced, given to the owner after 2 hours, or not an answer
    if r["state"] != "needs_you":
        outcome = "The session went on"  # for example, the owner answered on the item page
    elif answer.get("to_owner") is True:
        try:
            ap._open_action(r["project"], r["work_id"], r["text"])
        except autopilot.LedgerConflict as exc:
            print(f"{NAME}: request {r['id']} not given to the owner yet: {exc}")
            return  # the request stays open, so the next answer or the 2-hour forward tries again
        outcome = "The QA lead gave it to the owner"
    else:
        def apply(conn, now):
            conn.execute("INSERT INTO agent_requests(session_id,kind,body,actor,created_at) VALUES (?,'reply',?,?,?)",
                         (r["session_id"], reply, NAME, now))
            return r["work_id"], {}

        try:
            ap.ledger._command(r["project"], NAME, f"{NAME}/answer/{r['id']}", "agent_request",
                               dict(id=r["work_id"], kind="reply", body=reply), apply)
        except autopilot.LedgerConflict as exc:
            print(f"{NAME}: the answer to request {r['id']} was not recorded: {exc}")
            return  # the request stays open, so it goes to the owner after 2 hours
        outcome = "The QA lead answered"
    with closing(ap._db()) as db, db:
        db.execute("UPDATE qa_requests SET outcome=?, done_at=? WHERE id=?", (outcome, time.time(), r["id"]))


def _forward_unanswered(ap, host_now):
    """Give the owner each request that the lead did not answer in FORWARD_SECONDS, while its session still waits."""
    with closing(ap._db()) as db:
        late = db.execute("SELECT q.*, s.state FROM qa_requests q JOIN agent_sessions s ON s.id=q.session_id "
                          "WHERE q.outcome IS NULL AND q.asked_at<=?", (host_now - FORWARD_SECONDS,)).fetchall()
    for r in late:
        if r["state"] == "needs_you":
            try:
                ap._open_action(r["project"], r["work_id"], r["text"])
            except autopilot.LedgerConflict as exc:
                print(f"{NAME}: request {r['id']} not given to the owner yet: {exc}")
                continue  # it stays open, so the next minute tries again
        outcome = "Given to the owner: no answer in 2 hours" if r["state"] == "needs_you" else "The session went on"
        with closing(ap._db()) as db, db:
            db.execute("UPDATE qa_requests SET outcome=?, done_at=? WHERE id=?", (outcome, time.time(), r["id"]))
