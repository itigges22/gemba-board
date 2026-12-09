"""The Gemba plugin: an MCP server that lets a factory session report to the board.

Claude Code, Codex, Antigravity (agy) and OpenCode on the agent container all load it. A report is written to
~/gemba-sessions/<session>/report.json; the board's autopilot reads it within a minute. A plan session's
done report carries the plan, which the autopilot applies itself unless it needs the owner's product decision; a
review session's carries the verdict. The board sends a first question or blocker back to the agent; the next one
puts an action on the owner's My actions (and so a ping).
Standard library only, so it runs with the system python3.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time

SESSIONS = Path.home() / "gemba-sessions"
SESSION_NAME = r"gf-[0-9]+(-plan|-review)?|factory-qa"
QA_LEAD = "factory-qa"  # the factory QA lead (gemba/agents/factory_qa.py), which is not a work item
STATUSES = ("progress", "question", "blocked", "done")
GOALS = ("reached", "not reached")
# The longest wait for a time. The board wakes the session at that time (autopilot.WAITS_UNTIL).
WAIT_DAYS = 30
# gemba-session result gives the board this many bytes of a report at most.
LONGEST_REPORT = 250000
# The board's plan fields (ledger.PLAN_FIELDS; a board test keeps the two lists equal).
PLAN_FIELDS = ("recipient", "opportunity", "expected_change", "slice", "exclusions", "service_class", "dependencies",
               "capacity_estimate", "verification_pipeline", "downstream_approver")
PLAN = {
    "type": "object",
    "description": "A plan session's plan, required with status done.",
    "properties": {
        "recommendation": {"type": "string", "enum": ["ready", "deferred", "declined", "duplicate", "already_done"]},
        "repository": {"type": "string", "description": "The repository the work belongs in, as GitHub names it"},
        "product_question": {"type": "string", "description": (
            "A decision about the direction of the roadmap (which main goal comes first), or an empty string. "
            "All other decisions are yours, including scope and priority: decide them and say why in the plan.")},
        "acceptance": {"type": "string", "description": "Acceptance criteria a reviewer can check"},
        "size": {"type": "string", "enum": ["small", "normal", "large"], "description": (
            "The size of the build. small: the plan tells exactly what to do and the build needs no design decision, "
            "so a small model can do it. large: many parts must agree, or the build needs design decisions.")},
        "duplicate_of": {"type": "integer", "description": "With recommendation duplicate: n of the board item GF-n it repeats"},
        "until": {"type": "string", "description": (
            "With recommendation deferred: the day the board sends the item back to New requests, YYYY-MM-DD, after "
            "today and at most 90 days away")},
        **{f: {"type": "string"} for f in PLAN_FIELDS},
    },
    "required": ["recommendation", "repository", "product_question", "acceptance", "size", *PLAN_FIELDS],
}
TEXT = {"type": "string"}
# An agent's request to the owner. The board writes the owner's action from these parts (autopilot.REQUEST_FIELDS; a board test
# keeps the two lists equal), and sends a request without them back to the agent.
REQUEST_FIELDS = ("decision", "background", "recommendation", "mark_done", "reply")
REQUEST = {
    "type": "object",
    "description": (
        "Your request to the owner, required with status question, with status blocked without blocked_by, and with a "
        "plan that has a product_question. Write "
        "each part in everyday words for a person who does not write software: no names of code, files, branches, "
        "checks or tools, and no item or pull request numbers. The technical details go in the summary."),
    "properties": {
        "decision": {"type": "string", "description": "One sentence of 25 words or fewer: what the owner must decide or do"},
        "background": {"type": "string", "description": (
            "Two or three sentences for a reader who does not remember this work: what the work is, what happened, "
            "and why you need the owner. Name each thing that you speak of, for example which page and which button")},
        "recommendation": {"type": "string", "description": "What you recommend, and why"},
        "mark_done": {"type": "string", "description": "What you do when the owner presses Mark done and writes no reply"},
        "reply": {"type": "string", "description": "What the owner can write in a reply, and what you do then"},
    },
    "required": list(REQUEST_FIELDS),
}
# The measures that a proposal can name: the keys of MEASURES in gemba/work/improvement.py, which checks them again.
PROPOSAL_MEASURES = ["lead_time", "rework", "tokens", "requests"]
# Forms the agents fill in on the board with any report (docs/autopilot-factory.md, sections 1 and 4).
FORMS = {
    "new_items": {"type": "array", "description": (
        "New work you found that is outside this item: each becomes a board item in New requests, and the factory "
        "plans it."), "items": {"type": "object", "properties": {"title": TEXT, "detail": TEXT, "project": {
            "type": "string", "description": (
                "Only the factory QA lead, and only when the board has more than one project with the autopilot on: "
                "the project for this item.")}}, "required": ["title"]}},
    "split": {"type": "array", "items": TEXT, "description": (
        "This item is too large for one pull request: the title of each part after the first. This item's build "
        "does the first part only. Each part becomes a child item that starts after the part before it is finished.")},
    "schedule": {"type": "object", "description": "Roadmap days for this item, YYYY-MM-DD.",
                 "properties": {"start": TEXT, "target": TEXT}, "required": ["start", "target"]},
    "signal": {"type": "object", "description": (
        "A problem in the factory's flow that keeps coming back, such as a flaky check or a slow merge queue. "
        "The board records it as an item for the factory to investigate."),
               "properties": {"title": TEXT, "detail": TEXT}, "required": ["title", "detail"]},
    "proposal": {"type": "object", "description": (
        "A process improvement to the factory or the Gemba board. The owner approves or declines it, so make your case: "
        "the problem, why it matters, the benefit, the cost and the risk. measure: the one factory measure that the "
        "change must make lower. The Improvements page shows that measure before and after the change."),
                 "properties": {**{f: TEXT for f in ("question", "hypothesis", "intervention", "case")},
                                "measure": {"type": "string", "enum": PROPOSAL_MEASURES},
                                "project": {"type": "string", "description": (
                                    "Only the factory QA lead, and only when the autopilot is on for more than one "
                                    "project: the project whose flow the change speeds up.")}},
                 "required": ["question", "hypothesis", "intervention", "measure", "case"]},
}


# The fields that only the factory QA lead sends (gemba/agents/factory_qa.py reads them).
QA_FIELDS = {
    "answers": {"type": "array", "description": (
        "Only the factory QA lead: your answers to the requests that the board gave you. reply goes to the agent that "
        "asked. to_owner: true puts the request on the owner's My actions; use it only when the request truly needs the owner."),
                "items": {"type": "object", "properties": {"request": {"type": "integer"}, "reply": TEXT,
                                                           "to_owner": {"type": "boolean"}}, "required": ["request"]}},
    "daily_summary": {"type": "string", "description": (
        "Only the factory QA lead: today's summary for the owner. The Flow page shows it until the next one.")},
    "owner_note": {"type": "string", "description": (
        "Only the factory QA lead: a short note that the owner must read, such as a pull request that changes one of the owner's "
        "standing rules and waits for the owner's merge. It shows as one factory alert, and a new note replaces it. An empty "
        "text ends the note. Leave the field out while the note stays.")},
    "alert_work": {"type": "array", "description": (
        "Only the factory QA lead: for each factory alert that you work on, the alert's number and one sentence on what "
        "you do to repair it now. The Alerts page shows it to the owner. Send it when you start and each time it changes."),
                   "items": {"type": "object", "properties": {"alert": {"type": "integer"}, "doing": TEXT},
                             "required": ["alert", "doing"]}},
    "waits": {"type": "array", "description": (
        "Only the factory QA lead: for each wait that you checked, the item's number, what it waits for and what you "
        "did. end: true makes the board end the item's wait for other items, so that the board starts the item in "
        "roadmap order. The Alerts page shows the record to the owner."),
              "items": {"type": "object", "properties": {"item": {"type": "integer"}, "wait": TEXT, "action": TEXT,
                                                         "end": {"type": "boolean"}},
                        "required": ["item", "wait", "action"]}},
}


def qa_fields(arguments):
    """The QA lead's fields, checked, or a message that tells the lead what to fix."""
    found = {}
    answers = arguments.get("answers") or []
    if not isinstance(answers, list) or len(answers) > 20 or not all(
            isinstance(a, dict) and type(a.get("request")) is int
            and (a.get("to_owner") is True or (isinstance(a.get("reply"), str) and a["reply"].strip()))
            for a in answers):
        return "answers is a list of at most 20 entries. Each has request (its number) and reply (a text) or to_owner: true."
    if answers:
        found["answers"] = [{"request": a["request"], "to_owner": True} if a.get("to_owner") is True
                            else {"request": a["request"], "reply": a["reply"][:16000]} for a in answers]
    alert_work = arguments.get("alert_work") or []
    if not isinstance(alert_work, list) or len(alert_work) > 20 or not all(
            isinstance(w, dict) and type(w.get("alert")) is int and isinstance(w.get("doing"), str) and w["doing"].strip()
            for w in alert_work):
        return "alert_work is a list of at most 20 entries. Each has alert (its number) and doing (a text)."
    if alert_work:
        found["alert_work"] = [{"alert": w["alert"], "doing": w["doing"][:1000]} for w in alert_work]
    waits = arguments.get("waits") or []
    if not isinstance(waits, list) or len(waits) > 20 or not all(
            isinstance(w, dict) and type(w.get("item")) is int and all(
                isinstance(w.get(name), str) and w[name].strip() for name in ("wait", "action"))
            for w in waits):
        return "waits is a list of at most 20 entries. Each has item (its number), wait (a text) and action (a text)."
    if waits:
        found["waits"] = [{"item": w["item"], "wait": w["wait"][:500], "action": w["action"][:500],
                           "end": w.get("end") is True} for w in waits]
    for name, longest in (("daily_summary", 8000), ("owner_note", 2000)):
        if arguments.get(name) is not None:
            if not isinstance(arguments[name], str):
                return f"{name} is a text."
            found[name] = arguments[name][:longest]
    return found


def forms(arguments):
    """The forms in the report, checked, or a message that tells the agent what to fix."""
    found = {}
    for name in FORMS:
        value = arguments.get(name)
        if value in (None, [], {}):
            continue
        if name in ("new_items", "split"):
            if not isinstance(value, list) or len(value) > 20:
                return f"{name} must be a list of at most 20 entries."
            if name == "split" and not all(isinstance(t, str) and t.strip() for t in value):
                return "split must be a list of titles."
            if name == "new_items" and not all(isinstance(i, dict) and isinstance(i.get("title"), str)
                                               and i["title"].strip() for i in value):
                return "Each of new_items needs a title."
            if name == "split":
                found[name] = [t[:500] for t in value]
            else:
                found[name] = []
                for i in value:
                    item = {"title": i["title"][:500], "detail": str(i.get("detail", ""))[:4000]}
                    if isinstance(i.get("project"), str) and i["project"].strip():
                        item["project"] = i["project"][:100]  # only the factory QA lead needs it, with many projects
                    found[name].append(item)
        else:
            required = FORMS[name]["required"]
            if not isinstance(value, dict) or not all(isinstance(value.get(f), str) and value[f].strip() for f in required):
                return f"{name} needs text for: " + ", ".join(required)
            if name == "proposal" and value["measure"] not in PROPOSAL_MEASURES:
                return "proposal measure must be one of: " + ", ".join(PROPOSAL_MEASURES)
            found[name] = {f: value[f][:4000] for f in required}
            if name == "proposal" and isinstance(value.get("project"), str):
                found[name]["project"] = value["project"][:100]
    return found


TOOL = {
    "name": "report",
    "description": (
        "Report to the Gemba board. status: progress (a short update), "
        "question (only a decision about the direction of the roadmap; decide all other questions yourself), "
        "blocked (you cannot go on without a step only the owner can do, such as a sign-in; give numbered steps, each with the direct link to the page "
        "where the owner does it and the exact button or text. Never ask the owner to push, open or edit a pull request: report "
        "done, and the board publishes it), done (the task is finished: summary lists the commits, the tests "
        "you ran with their results, and what you did not check). A plan session's done report includes plan; "
        "a review session's includes verdict. Answers arrive as a message in this session. With any status you can also "
        "fill in the board's forms: new_items, split, schedule, signal and proposal. When you are blocked until other "
        "board items are merged, report blocked with blocked_by: the board starts those items first and wakes you. "
        "When you cannot go on before a time, report blocked with wait_until: the board wakes you at that time. Never "
        "wait in the session with sleep or a loop."),
    "inputSchema": {
        "type": "object",
        "properties": {
            "session": {"type": "string", "description": "Your session name, from your first message (gf-...)"},
            "status": {"type": "string", "enum": list(STATUSES)},
            "summary": {"type": "string", "description": "What the owner should read, in plain language"},
            "plan": PLAN,
            "verdict": {"type": "string", "enum": ["approve", "changes"],
                        "description": "A review session's verdict, required with status done. The session of a "
                                       "\"Review PR\" item sends it also: on approve, the board merges the "
                                       "reviewed commit of the pull request"},
            "request": REQUEST,
            "goal": {"type": "string", "enum": list(GOALS), "description": (
                "A build session's result, required with status done. reached: the work does all that the item asks. "
                "not reached: the work is correct and must merge, but its result shows that the goal of the item is not "
                "reached, for example a gate that measured a failure. A check, a review or the merge queue that stops "
                "the merge is not a reason for not reached. The board then does not close the item, and the items that wait "
                "for it do not start.")},
            "blocked_by": {"type": "array", "items": {"type": "integer"}, "description": (
                "With status blocked: the numbers n of the board items GF-n that must be merged before you can go on. "
                "The owner gets no action; the board sends you a message when each one is done or closed.")},
            "wait_until": {"type": "string", "description": (
                "With status blocked: the time in UTC before which you cannot go on, for example 2026-12-08T21:20:00Z, "
                f"at most {WAIT_DAYS} days away. Examples: the end of a comment period, or the end of a long command "
                "that you started in the background with its output in a file. The owner gets no action; your session "
                "holds no agent slot, and the board sends you a message at that time. Choose the earliest time at "
                "which you can go on. A wait of hours or days is only for a step of an outside person, such as a "
                "comment period.")},
            **FORMS,
            **QA_FIELDS,
        },
        "required": ["session", "status", "summary"],
    },
}


def own_session():
    """The name of the tmux session that this plugin runs in, or None when it does not run in one."""
    try:
        panes = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_pid} #{session_name}"],
                               capture_output=True, text=True).stdout
        session_of = dict(line.split(" ", 1) for line in panes.splitlines())
        pid = str(os.getpid())
        while pid not in session_of:
            # The fields of /proc/<pid>/stat after the command name: the state, then the parent.
            pid = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]
        return session_of[pid]
    except OSError:  # no tmux, no /proc, or the walk went above the first process
        return None


def wait_time(text):
    """The time of wait_until in seconds since 1970, or None when it is not a UTC time from now to WAIT_DAYS away."""
    try:
        until = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if until.utcoffset() is None or until.utcoffset().total_seconds() != 0:
        return None
    seconds = until.timestamp()
    return seconds if time.time() < seconds <= time.time() + WAIT_DAYS * 86400 else None


def waits_for_the_board(folder):
    """True when the last report asks the board for a step (done, question or blocked) and the board sent the
    session no message after it. Each message of the board to the session is saved as reply.md."""
    try:
        last = json.loads((folder / "report.json").read_text())
        reported = (folder / "report.json").stat().st_mtime
    except (OSError, ValueError):
        return False
    reply = folder / "reply.md"
    answered = reply.exists() and reply.stat().st_mtime >= reported
    return isinstance(last, dict) and last.get("status") != "progress" and not answered


def report(arguments):
    session, status, summary = (arguments.get(k) for k in ("session", "status", "summary"))
    if not isinstance(session, str) or not re.fullmatch(SESSION_NAME, session):
        return "Unknown session name; use the name from your first message (gf-...)."
    # A build session must not send its review's verdict.
    # shortcut: all sessions run as one user, so this stops a wrong name, not an agent that writes report.json
    # itself. Give the review sessions their own user when that must be a lock.
    own = own_session()
    if own != session and re.fullmatch(SESSION_NAME, own or ""):
        return f"You are session {own}: report with that name. A session reports only for itself."
    folder = SESSIONS / session
    if not folder.is_dir():
        return f"No factory session named {session} on this host."
    if status not in STATUSES or not isinstance(summary, str) or not summary.strip():
        return "Give a status (progress, question, blocked or done) and a summary."
    plan, verdict = arguments.get("plan"), arguments.get("verdict")
    if status == "done" and session.endswith("-plan"):
        if not isinstance(plan, dict):
            return "A plan session's done report needs plan."
        missing = [f for f in PLAN["required"] if not isinstance(plan.get(f), str)]
        if missing:
            return "A plan session's done report needs plan with text for: " + ", ".join(missing)
        # The agents' clients do not enforce the schema's enum, and the board acts only on these exact words.
        recommendations = PLAN["properties"]["recommendation"]["enum"]
        if plan["recommendation"] not in recommendations:
            return ("plan.recommendation must be exactly one of: " + ", ".join(recommendations)
                    + ". Put your reasoning in the summary, and the scope in acceptance.")
        if plan["size"] not in PLAN["properties"]["size"]["enum"]:
            return "plan.size must be exactly one of: small, normal, large."
        # The board stores acceptance up to 16384 characters and each plan field up to 2000 (ledger.py).
        # Cutting a field would lose the end of the plan without a word, so refuse it.
        too_long = [f for f in PLAN["required"] if len(plan[f]) > (16384 if f == "acceptance" else 2000)]
        if too_long:
            return ("These plan fields are too long: " + ", ".join(too_long) + ". Acceptance takes at most 16384 "
                    "characters and each other field 2000. Shorten them, or split the item.")
        if plan["recommendation"] == "duplicate" and type(plan.get("duplicate_of")) is not int:
            return "With recommendation duplicate, give duplicate_of: the number n of the board item GF-n it repeats."
        if plan["recommendation"] == "deferred" and not re.fullmatch(r"\d{4}-\d{2}-\d{2}", str(plan.get("until", ""))):
            return ("With recommendation deferred, give until: the day the item comes back, YYYY-MM-DD, at most 90 "
                    "days away. Work that waits for other board items is not deferred: report blocked with blocked_by.")
    if status == "done" and session.endswith("-review") and verdict not in ("approve", "changes"):
        return "A review session's done report needs verdict: approve or changes."
    build = re.fullmatch(r"gf-[0-9]+", session) is not None
    if status == "done" and build and arguments.get("goal") not in GOALS:
        return ("A build session's done report needs goal: reached or not reached. Give not reached when the work must "
                "merge but its result shows that the goal of the item is not reached, for example a gate that "
                "measured a failure.")
    filled = forms(arguments)
    if isinstance(filled, str):
        return filled
    if session == QA_LEAD:
        qa = qa_fields(arguments)
        if isinstance(qa, str):
            return qa
        filled.update(qa)
    elif any(arguments.get(name) for name in QA_FIELDS):
        return "Only the factory QA lead sends " + ", ".join(QA_FIELDS) + "."
    if status == "done" and build:
        filled["goal"] = arguments["goal"]
    blocked_by = arguments.get("blocked_by") or []
    if blocked_by:
        if status != "blocked" or not isinstance(blocked_by, list) or len(blocked_by) > 10 \
                or not all(type(n) is int and n > 0 for n in blocked_by):
            return "blocked_by goes with status blocked, and is a list of at most 10 board item numbers, for example [192]."
        filled["blocked_by"] = blocked_by
    wait_until = arguments.get("wait_until") or None  # some clients send an empty text for a field they do not use
    if wait_until is not None:
        until = wait_time(wait_until)
        if status != "blocked" or blocked_by or until is None:
            return (f"wait_until goes with status blocked and without blocked_by, and is a time in UTC from now to "
                    f"{WAIT_DAYS} days away, for example 2026-12-08T21:20:00Z.")
        filled["wait_until"] = until
    fields = {"status": status, "summary": summary[:20000], "at": time.time(), **filled}
    # A report that waits for other items needs no request, but it may carry one for when the board cannot wait for them.
    request = arguments.get("request")
    asks = status == "question" or (status == "blocked" and not blocked_by and wait_until is None) \
        or (status == "done" and session.endswith("-plan") and plan["product_question"].strip())
    if asks or request is not None:
        if not isinstance(request, dict) or not all(isinstance(request.get(f), str) and request[f].strip() for f in REQUEST_FIELDS):
            return "A report that asks for the owner needs request with text for: " + ", ".join(REQUEST_FIELDS)
        fields["request"] = {f: request[f][:1000] for f in REQUEST_FIELDS}
    if status == "done" and session.endswith("-plan"):
        fields["plan"] = {f: plan[f] for f in PLAN["required"]}
        if type(plan.get("duplicate_of")) is int:
            fields["plan"]["duplicate_of"] = plan["duplicate_of"]
        if plan["recommendation"] == "deferred":
            fields["plan"]["until"] = plan["until"]
    # A review session's verdict, or the verdict of the build session that reviewed a pull request.
    if status == "done" and verdict in ("approve", "changes"):
        fields["verdict"] = verdict
    record = json.dumps(fields)
    if len(record) > LONGEST_REPORT:
        return "The report is too long for the board. Make the summary and the forms shorter, then report again."
    with open(folder / "reports.jsonl", "a") as log:
        log.write(record + "\n")
    # The board reads only the last report, one time each minute. A progress report 4 seconds after "done" replaced
    # it: the board never saw "done" and took the session as silent (2026-12-07).
    if status == "progress" and waits_for_the_board(folder):
        return "Recorded. Your last report stands, because the board did not answer it yet."
    # Replace atomically so the board never reads half a report.
    (folder / "report.json.new").write_text(record)
    os.replace(folder / "report.json.new", folder / "report.json")
    return "Reported to the Gemba board."


def answer(message):
    method, params = message.get("method"), message.get("params") or {}
    if method == "initialize":
        return {"protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}}, "serverInfo": {"name": "gemba", "version": "1"}}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call" and params.get("name") == "report":
        return {"content": [{"type": "text", "text": report(params.get("arguments") or {})}]}
    if method == "ping":
        return {}
    raise LookupError(method)


def main():
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        if "id" not in message:
            continue  # a notification needs no answer
        try:
            reply = {"jsonrpc": "2.0", "id": message["id"], "result": answer(message)}
        except LookupError:
            reply = {"jsonrpc": "2.0", "id": message["id"], "error": {"code": -32601, "message": "Method not found"}}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
