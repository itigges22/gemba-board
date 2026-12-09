"""The pages show the agents' work and say who fills each form (docs/autopilot-factory.md sections 4 and 6)."""
from contextlib import closing
import sqlite3

from fastapi.testclient import TestClient

from gemba.agents import model_choice
from gemba.measures import sonar_key
from gemba.accounts.access import password_hash
from gemba.agents.autopilot import Autopilot
from gemba.pages.web import create_app

ORIGIN = "https://board.example.test"


def owner_board(tmp_path):
    app = create_app(root=tmp_path, project="P", origin=ORIGIN)
    app.state.workflow.register_project("P", "admin", "register", revision=1, steward="steward", repos=["repo/test"], hosts=["host"])
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    owner = TestClient(app, base_url=ORIGIN)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": ORIGIN})
    return app, owner


def test_the_header_counts_the_working_agent_sessions(tmp_path):
    app, owner = owner_board(tmp_path)
    work = app.state.ledger.capture("P", "planner", "capture", "Build it")["id"]
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,started_at,updated_at) "
                   "VALUES ('P',?,'gf-a','build','claude','working','t','t'),('P',?,'gf-b','plan','codex','needs_you','t','t')",
                   (work, work))

    shell = owner.get("/api/shell").json()

    assert shell["working"] == 1


def test_improvements_without_records_show_the_agents_work(tmp_path):
    app, owner = owner_board(tmp_path)
    work = app.state.ledger.capture("P", "planner", "capture", "Build it")["id"]
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,started_at,updated_at,report,report_status) "
                   "VALUES ('P',?,'gf-a','build','claude','needs_you','t','t','The check fails on main.\n\nDetails.','blocked')",
                   (work,))

    page = owner.get("/api/improvements").json()

    assert page["rows"] == []
    # The page shows the first paragraph of the report of each open agent session.
    assert [(s["work_id"], s["state"], s["report_status"], s["report"]) for s in page["sessions"]] == [
        (work, "Waiting for you", "blocked", "The check fails on main.")]


def test_each_improvement_shows_its_result(tmp_path):
    app, owner = owner_board(tmp_path)
    waiting = app.state.ledger.capture("P", "agent", "c1", "Improvement: Shorter plans", detail="Measure: rework")["id"]
    delivered = app.state.ledger.capture("P", "agent", "c2", "Improvement: Fewer requests", detail="Measure: requests")["id"]
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("INSERT INTO events(project,work_id,actor,command,payload,created_at) "
                   "VALUES ('P',?,'autopilot','transition','{\"state\": \"done\"}','2026-11-21T00:00:00Z')", (delivered,))

    page = owner.get("/api/improvements").json()

    # The board has no history before the delivered change, so that change has no normal range to compare with.
    assert [(r["id"], r["measure"], r["result"], r["charts"]) for r in page["rows"]] == [
        (delivered, "Requests to the owner for each item", "Not enough history", []),
        (waiting, "Changes requested for each delivered item", "Not delivered yet", [])]


def test_the_agent_panel_links_the_merged_pull_requests_of_the_item(tmp_path):
    app, owner = owner_board(tmp_path)
    work = app.state.ledger.capture("P", "planner", "capture", "Build it")["id"]
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,started_at,updated_at) "
                   "VALUES ('P',?,'gf-a','build','claude','working','t','t')", (work,))
        db.execute("INSERT INTO events(project,work_id,actor,command,payload,created_at) VALUES ('P',?,'autopilot','transition',?,'t')",
                   (work, '{"reason": "Merged as https://github.com/example/project/pull/7. Built by claude."}'))

    page = owner.get("/api/improvements").json()

    assert page["sessions"][0]["merged"] == ["https://github.com/example/project/pull/7"]


def test_a_reply_that_waits_for_a_slot_is_not_shown_as_the_agent_waiting_for_the_owner(tmp_path):
    # GF-479: the owner answered a blocked build, and the reply waited 11 minutes for a free agent slot. The item page
    # said "The agent waits for you" during that time.
    app, owner = owner_board(tmp_path)
    work = app.state.ledger.capture("P", "planner", "capture", "Build it")["id"]
    noon = "2026-12-02T12:00:00Z"
    with closing(app.state.ledger._connect()) as db, db:
        session = db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,reason,started_at,updated_at) "
                             "VALUES ('P',?,'gf-a','build','codex','needs_you','Agent blocked',?,?)", (work, noon, noon)).lastrowid
        db.execute("INSERT INTO agent_requests(session_id,kind,body,actor,created_at) VALUES (?,'reply','Go on.','owner',?)",
                   (session, noon))

    agent = owner.get(f"/api/work/{work}").json()["agent"]
    listed = owner.get("/api/improvements").json()["sessions"][0]

    assert (agent["state"], agent["reason"]) == ("reply_waits", None)
    assert listed["state"] == "Your reply waits for a free agent slot"

    # A stop does not wait for a slot, and a working session holds its slot, so neither shows the waiting reply.
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("UPDATE agent_requests SET kind='stop'")
    assert owner.get(f"/api/work/{work}").json()["agent"]["state"] == "needs_you"
    with closing(app.state.ledger._connect()) as db, db:
        db.execute("UPDATE agent_requests SET kind='reply'")
        db.execute("UPDATE agent_sessions SET state='working'")
    assert owner.get("/api/improvements").json()["sessions"][0]["state"] != "Your reply waits for a free agent slot"


def test_operations_gives_the_owner_the_autopilot_controls_and_the_plan(tmp_path):
    app, owner = owner_board(tmp_path)

    page = owner.get("/api/operations").json()

    assert (page["autopilot_on"], page["agents_limit"], page["agents_working"]) == (False, 2, 0)
    assert [form["title"] for form in page["autopilot_forms"]] == ["Autopilot", "Agents at one time", "Work branch"]
    assert page["autopilot_forms"][0]["buttons"][0]["label"] == "Turn the autopilot on"
    assert (page["repository"], page["work_branch"]) == ("repo/test", "dev")


def test_the_owner_sets_the_work_branch_and_the_other_forms_keep_it(tmp_path):
    app, owner = owner_board(tmp_path)
    csrf = owner.get("/api/operations").json()["csrf"]

    owner.post("/operations/autopilot", headers={"origin": ORIGIN},
               data={"csrf": csrf, "key": "b1", "enabled": "off", "max_sessions": "2", "branch": "main"})
    owner.post("/operations/autopilot", headers={"origin": ORIGIN},
               data={"csrf": csrf, "key": "b2", "enabled": "on", "max_sessions": "3"})

    page = owner.get("/api/operations").json()
    assert (page["work_branch"], page["autopilot_on"], page["agents_limit"]) == ("main", True, 3)


def test_the_owner_writes_the_plan_and_the_floor_shows_its_stages(tmp_path):
    app, owner = owner_board(tmp_path)
    csrf = owner.get("/api/operations").json()["csrf"]

    owner.post("/operations/autopilot", headers={"origin": ORIGIN},
               data={"csrf": csrf, "key": "p1", "enabled": "off", "max_sessions": "2",
                     "plan": "Clean-up: the code health work (#262)\n* Test: a prototype\n* Refactor: the layout\nRelease"})
    # A form with no plan field, such as "Agents at one time", keeps the plan.
    owner.post("/operations/autopilot", headers={"origin": ORIGIN},
               data={"csrf": csrf, "key": "p2", "enabled": "off", "max_sessions": "3"})

    assert owner.get("/api/floor").json()["stages"] == [
        {"name": "Clean-up", "text": "the code health work (#262)", "state": "done",
         "issues": ["https://github.com/repo/test/issues/262"]},
        {"name": "Test", "text": "a prototype", "state": "now", "issues": []},
        {"name": "Refactor", "text": "the layout", "state": "now", "issues": []},
        {"name": "Release", "text": "", "state": "later", "issues": []}]


def test_the_autopilot_cannot_be_turned_on_for_a_project_with_no_repository(tmp_path):
    app = create_app(root=tmp_path, project="P", origin=ORIGIN)  # "P" is not registered with a repository
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    owner = TestClient(app, base_url=ORIGIN)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": ORIGIN})
    csrf = owner.get("/api/operations").json()["csrf"]

    turned_on = owner.post("/operations/autopilot", headers={"origin": ORIGIN},
                           data={"csrf": csrf, "key": "on-1", "enabled": "on", "max_sessions": "2"})

    assert (turned_on.status_code, "has no repository" in turned_on.text) == (400, True)
    assert owner.get("/api/operations").json()["autopilot_on"] is False


def test_the_gemba_roadmap_shows_only_the_improvement_proposals_and_the_flow_signals(tmp_path):
    app, owner = owner_board(tmp_path)
    app.state.ledger.capture("P", "planner", "capture", "Ship the product feature")
    app.state.ledger.capture("P", "gf-1", "proposal", "Improvement: Fewer review rounds")
    app.state.ledger.capture("P", "gf-1", "signal", "Signal: The lint check fails at random")

    def titles(chart):
        return sorted(row["title"] for group in chart["groups"] for row in group["rows"])

    product = owner.get("/api/roadmap").json()
    gemba = owner.get("/api/roadmap?board=gemba").json()

    assert (product["board"], titles(product)) == ("product", ["Ship the product feature"])
    assert gemba["board"] == "gemba"
    assert titles(gemba) == ["Improvement: Fewer review rounds", "Signal: The lint check fails at random"]
    assert owner.get("/api/roadmap?board=other").status_code == 404


def test_my_actions_say_what_the_owner_does_and_the_owner_approves_a_proposal_and_closes_an_update_there(tmp_path):
    app, owner = owner_board(tmp_path)
    ledger, autopilot = app.state.ledger, Autopilot(app.state.ledger)
    autopilot.save_settings("P", "owner", "s1", False, 1)
    proposal = ledger.capture("P", "gf-1", "c1", "Improvement: Fewer review rounds")
    ledger.transition("P", "gf-1", "t1", proposal["id"], proposal["version"], "discovery")
    autopilot._open_action("P", proposal["id"], "Process improvement: Fewer review rounds. The case: Reviews wait.")
    update = ledger.capture("P", "planner", "c2", "Build it")["id"]
    autopilot._open_action("P", update, f"GF-{update}: Publish failed.")

    page = owner.get("/api/work?view=actions").json()
    decide, read = page["actions"]

    assert (decide["do"], decide["work_id"]) == ("decide", proposal["id"])
    assert (read["do"], read["work_id"]) == ("done", update)
    [decide_form] = owner.get(f"/api/work/{proposal['id']}").json()["actions"][0]["forms"]
    assert [button["label"] for button in decide_form["buttons"]] == ["Approve", "Decline"]
    assert "note" in [field["name"] for field in decide_form["fields"]]
    approved = owner.post(f"/work/{proposal['id']}/actions/{decide['id']}/proposal", headers={"origin": ORIGIN}, follow_redirects=False,
                          data={"csrf": page["csrf"], "key": "approve-1", "version": decide["version"],
                                "work_version": decide["work_version"], "decision": "approve", "note": "Only for small builds."})
    closed = owner.post(f"/work/{update}/actions/{read['id']}/complete", headers={"origin": ORIGIN}, follow_redirects=False,
                        data={"csrf": page["csrf"], "key": "done-1", "from": "work", "version": read["version"]})

    assert approved.status_code == closed.status_code == 303
    assert closed.headers["location"].startswith("/?view=actions")
    assert ledger.get_work("P", proposal["id"])["state"] == "needs_triage"
    assert [m["body"] for m in ledger.messages("P", proposal["id"])] == ["Only for small builds."]
    assert [a for a in ledger.list_actions("P") if a["state"] == "open"] == []
    assert owner.get("/api/work?view=actions").json()["actions"] == []


def test_the_owner_approves_a_larger_department_in_my_actions_and_the_size_goes_up(tmp_path):
    app, owner = owner_board(tmp_path)
    autopilot = Autopilot(app.state.ledger)
    autopilot.save_settings("P", "owner", "s1", False, 3)
    autopilot.set_size("P", "owner", "size-1", "engineering", 1)
    # This call stands in for a tick that found Engineering short for an hour; test_autopilot has the rule.
    autopilot._ask_for_size("P", "engineering", waiting=2, size=1, ask_size=2, total=3, ask_total=None)

    page = owner.get("/api/work?view=actions").json()
    [request] = page["actions"]
    engineering = owner.get("/api/departments").json()["departments"][1]
    assert request["do"] == "decide"
    assert engineering["request"] == request["work_id"]

    approved = owner.post(f"/work/{request['work_id']}/actions/{request['id']}/proposal", headers={"origin": ORIGIN},
                          follow_redirects=False,
                          data={"csrf": page["csrf"], "key": "approve-1", "version": request["version"],
                                "work_version": request["work_version"], "decision": "approve"})

    assert approved.status_code == 303
    engineering = owner.get("/api/departments").json()["departments"][1]
    assert (engineering["slots"], engineering["approved"], engineering["request"]) == (2, 2, None)
    assert owner.get("/api/work?view=actions").json()["actions"] == []


def test_a_busy_database_gives_a_page_that_says_try_again(tmp_path, monkeypatch):
    app, owner = owner_board(tmp_path)
    ledger, autopilot = app.state.ledger, Autopilot(app.state.ledger)
    autopilot.save_settings("P", "owner", "s1", False, 1)
    proposal = ledger.capture("P", "gf-1", "c1", "Improvement: Fewer review rounds")
    ledger.transition("P", "gf-1", "t1", proposal["id"], proposal["version"], "discovery")
    autopilot._open_action("P", proposal["id"], "Process improvement: Fewer review rounds.")
    page = owner.get("/api/work?view=actions").json()
    [decide] = page["actions"]

    def busy(*arguments):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Autopilot, "decide", busy)
    refused = owner.post(f"/work/{proposal['id']}/actions/{decide['id']}/proposal", headers={"origin": ORIGIN, "accept": "text/html"},
                         data={"csrf": page["csrf"], "key": "approve-1", "version": decide["version"],
                               "work_version": decide["work_version"], "decision": "approve"})

    assert refused.status_code == 503
    assert "The board is busy. Try again." in refused.text


def test_the_owner_saves_the_key_and_the_two_lines_of_each_kind_of_work_and_no_page_or_record_shows_the_key(tmp_path):
    app, owner = owner_board(tmp_path)

    def models_part():
        page = owner.get("/api/operations")
        assert "key-of-the-owner" not in page.text
        return next(part for part in page.json()["parts"] if part["id"] == "settings-models")

    csrf = owner.get("/api/operations").json()["csrf"]
    assert models_part()["now"] == "Each tool runs its usual model"
    assert [form["title"] for form in models_part()["forms"]] == ["Lowest score and highest cost of each kind of work"]
    # The form of the key is in the group Keys, with the other key of the board.
    keys = [part for part in owner.get("/api/operations").json()["parts"] if part["group"] == "Keys"]
    assert [(part["id"], part["now"]) for part in keys][0] == ("keys-models", "No key")
    assert keys[0]["forms"][0]["action"] == "/operations/models/key"

    saved = owner.post("/operations/models/key", headers={"origin": ORIGIN},
                       data={"csrf": csrf, "key": "k1", "api_key": " key-of-the-owner "}, follow_redirects=False)
    owner.post("/operations/models/scores", headers={"origin": ORIGIN},
               data={"csrf": csrf, "key": "s1", "plan": "70", "small_build": "30", "build": "80", "large_build": "90",
                     "review": "95", "plan_cost": "5000", "small_build_cost": "500", "build_cost": "2000",
                     "large_build_cost": "5000", "review_cost": "6000"})

    assert (saved.status_code, saved.headers["location"]) == (303, "/operations?saved=model-key#keys-models")
    assert "A key is saved. This page does not show it." in models_part()["notes"]
    with closing(app.state.ledger._connect()) as db:
        assert model_choice.settings(db)["key"] == "key-of-the-owner"
        assert model_choice.settings(db)["lowest"] == {"plan": 70, "small_build": 30, "build": 80, "large_build": 90,
                                                       "review": 95}
        assert model_choice.settings(db)["highest_cost"] == {"plan": 5000, "small_build": 500, "build": 2000,
                                                             "large_build": 5000, "review": 6000}
    # The key is in the settings of the models and in no other record: no event, no command and no receipt.
    with closing(sqlite3.connect(app.state.ledger.path)) as db:
        with_the_key = [line for line in db.iterdump() if "key-of-the-owner" in line]
    assert with_the_key == ["""INSERT INTO "model_settings" VALUES('key','key-of-the-owner');"""]
    other_files = [path for path in tmp_path.rglob("*") if path.is_file() and path != app.state.ledger.path]
    assert not [path for path in other_files if b"key-of-the-owner" in path.read_bytes()]

    wrong_key = owner.post("/operations/models/key", headers={"origin": ORIGIN},
                           data={"csrf": csrf, "key": "k2", "api_key": "a key with spaces"})
    wrong_score = owner.post("/operations/models/scores", headers={"origin": ORIGIN},
                             data={"csrf": csrf, "key": "s2", "plan": "70", "small_build": "30", "build": "eighty",
                                   "large_build": "90", "review": "95", "plan_cost": "5000", "small_build_cost": "500",
                                   "build_cost": "2000", "large_build_cost": "5000", "review_cost": "6000"})
    assert (wrong_key.status_code, wrong_score.status_code) == (400, 400)

    owner.post("/operations/models/key", headers={"origin": ORIGIN}, data={"csrf": csrf, "key": "k3", "api_key": ""})
    assert "To turn this on, enter a key of Artificial Analysis in the group Keys. A free key is enough." in models_part()["notes"]


def test_the_models_part_shows_the_choice_of_each_tool_and_the_models_with_no_score(tmp_path):
    app, owner = owner_board(tmp_path)
    with closing(app.state.ledger._connect()) as db, db:
        # Made-up models: the data of Artificial Analysis must not be in the repository.
        model_choice.record_read(db, rows=[("sun-9-1", "max", "Sun 9.1 (Max)", "2026-02-01", 58, 200),
                                           ("sun-9-1", "xhigh", "Sun 9.1 (Xhigh)", "2026-02-01", 52, 50),
                                           ("sun-9-1", "low", "Sun 9.1 (Low)", "2026-02-01", 30, 1250)])
        model_choice.record_tool_models(db, {"codex": {"models": [
            ["sun-9.1", "max"], ["sun-9.1", "xhigh"], ["sun-9.1", "low"], ["sun-9.1", "ultra"], ["sun-9.1", ""]]}})
        model_choice.save_setting(db, "small_build_cost", 100)
        model_choice.save_setting(db, "review", 95)
        model_choice.save_setting(db, "review_cost", 100)

    part = next(part for part in owner.get("/api/operations").json()["parts"] if part["id"] == "settings-models")

    assert part["now"] == "The board chooses the model"
    assert part["links"] == [{"label": "Artificial Analysis", "href": "https://artificialanalysis.ai"}]
    choice, no_score = part["tables"]
    # The max effort has the best score. It costs more than the highest cost of a small build, so a small build runs
    # the next effort. Only the max effort is good enough for a review, so a review runs it at any cost.
    assert choice["head"] == ["Tool", "Plan", "Small build", "Build", "Large build", "Review"]
    assert choice["rows"] == [["Codex", "sun-9.1 max · score 58 · cost 200", "sun-9.1 xhigh · score 52 · cost 50",
                               "sun-9.1 max · score 58 · cost 200", "sun-9.1 max · score 58 · cost 200",
                               "sun-9.1 max · score 58 · cost 200 (above the highest cost)"]]
    assert no_score["rows"] == [["Codex", "sun-9.1", "no effort, ultra"]]


class FakeSecretHost:
    """The agent container: it keeps each secret that the board sets, as gemba-session set-secret does on GitHub."""

    def __init__(self):
        self.secrets = []

    def set_secret(self, repository, name, value):
        self.secrets.append((repository, name, value))


def test_the_owner_enters_a_sonar_key_that_the_board_sends_to_github_and_does_not_keep(tmp_path, monkeypatch):
    app, owner = owner_board(tmp_path)
    app.state.factory_host = host = FakeSecretHost()
    monkeypatch.setattr(sonar_key, "accepted", lambda key: key == "sqp_the_new_key_of_the_owner")
    csrf = owner.get("/api/operations").json()["csrf"]

    wrong = owner.post("/operations/keys/sonar", headers={"origin": ORIGIN},
                       data={"csrf": csrf, "key": "s1", "new_key": "sqp_a_key_that_sonar_refuses", "expires": "2099-03-01"})
    sent = owner.post("/operations/keys/sonar", headers={"origin": ORIGIN}, follow_redirects=False,
                      data={"csrf": csrf, "key": "s2", "new_key": " sqp_the_new_key_of_the_owner ", "expires": "2099-03-01"})
    part = next(part for part in owner.get("/api/operations").json()["parts"] if part["id"] == "keys")

    assert wrong.status_code == 400
    assert (sent.status_code, sent.headers["location"]) == (303, "/operations?saved=sonar-key#keys")
    assert host.secrets == [("repo/test", "SONAR_TOKEN", "sqp_the_new_key_of_the_owner")]
    assert part["now"] == "Expires 2099-03-01"
    assert [form["title"] for form in part["forms"]] == ["Enter a new Sonar key"]
    # The page shows a "secret" field as a password field, so the key is not on the screen.
    assert part["forms"][0]["fields"][0]["kind"] == "secret"
    # No record and no file of the board holds the key.
    files = [path for path in tmp_path.rglob("*") if path.is_file()]
    assert not [path for path in files if b"sqp_the_new_key_of_the_owner" in path.read_bytes()]


def test_the_owner_chooses_the_model_of_a_kind_of_work_on_the_settings_page(tmp_path):
    app, owner = owner_board(tmp_path)
    with closing(app.state.ledger._connect()) as db, db:
        model_choice.record_tool_models(db, {"opencode": {"models": [["glm-6", "high"]]}})
    csrf = owner.get("/api/operations").json()["csrf"]
    choice = {f"own_{kind}": "" for kind in model_choice.KINDS} | {"own_plan": "opencode glm-6 high"}

    saved = owner.post("/operations/models/own", headers={"origin": ORIGIN}, data={"csrf": csrf, "key": "o1", **choice},
                       follow_redirects=False)

    assert (saved.status_code, saved.headers["location"]) == (303, "/operations?saved=model-own#settings-models")
    assert app.state.board.autopilot.models()["own"] == {"plan": {"tool": "opencode", "model": "glm-6", "effort": "high"}}
    # The form shows the choice, and offers each model that a tool reports.
    part = next(part for part in owner.get("/api/operations").json()["parts"] if part["id"] == "settings-models")
    plan = part["forms"][0]["fields"][0]
    assert (plan["value"], [option["label"] for option in plan["options"]]) == (
        "opencode glm-6 high", ["The board chooses", "Opencode: glm-6 (high)"])
    # A model that no tool reports is refused.
    wrong = owner.post("/operations/models/own", headers={"origin": ORIGIN},
                       data={"csrf": csrf, "key": "o2", **choice, "own_plan": "opencode other high"})
    assert wrong.status_code == 400
