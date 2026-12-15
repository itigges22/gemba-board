"""The pages that React draws: the data routes under /api, the page document, and the files of the bundle
(docs/decisions/0001-board-pages-in-react.md). The tests read ui/dist, which "npm run build" makes in ui/."""
from pathlib import Path
import re
import subprocess
import sys
import time
from contextlib import closing

from fastapi.testclient import TestClient

from gemba import jobs
from gemba.accounts.access import password_hash
from gemba.pages.web import create_app

REPO = Path(__file__).resolve().parents[3]
UI = REPO / "ui"


def test_the_shell_data_names_the_reader_the_project_and_the_counts(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    ledger, access = app.state.ledger, app.state.access
    access.enroll("owner", password_hash("long test password"), "P", "owner")
    access.enroll("viewer", password_hash("long test password"), "P", "viewer", int(time.time()) + 600)
    blocked = ledger.capture("P", "planner", "capture-1", "Blocked job")["id"]
    ledger.block("P", "steward", "block", blocked, 1, "owner", "Check logs", "CI passes on main", "2099-01-01T00:00:00Z")
    ledger.capture("P", "planner", "capture-2", "Waiting job")

    owner = TestClient(app, base_url=origin)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": origin})
    shell = owner.get("/api/shell").json()
    # A form that the page sends must carry the same token as a form on a server page.
    assert f'name="csrf" value="{shell.pop("csrf")}"' in owner.get("/work/999999").text
    assert shell == {
        "user": "owner", "role": "Owner", "project": "P", "projects": ["P"], "theme": "system",
        "triage": 1, "actions": 1, "autopilot_on": False, "working": 0, "alerts": 0, "unprotected": 0,
            "unprotected_since": None,
        "can_operate": True, "can_set_personal": True, "update": False,
    }

    viewer = TestClient(app, base_url=origin)
    viewer.post("/login", data={"name": "viewer", "password": "long test password"}, headers={"origin": origin})
    shell = viewer.get("/api/shell").json()
    assert (shell["user"], shell["role"], shell["actions"]) == ("viewer", "Viewer", 0)
    # The agent count and the record count are for a reader with the "operate" grant only.
    assert (shell["working"], shell["unprotected"], shell["can_operate"], shell["can_set_personal"]) == (None, None, False, False)
    # The alerts of the factory are for the same readers.
    assert shell["alerts"] is None and viewer.get("/api/alerts").status_code == 403


def test_server_page_shows_update_only_to_an_operator_when_one_exists(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    password = "long test password"
    app.state.access.enroll("owner", password_hash(password), "P", "owner")
    app.state.access.enroll("viewer", password_hash(password), "P", "viewer", int(time.time()) + 600)
    owner = TestClient(app, base_url=origin)
    viewer = TestClient(app, base_url=origin)
    for client, name in ((owner, "owner"), (viewer, "viewer")):
        client.post("/login", data={"name": name, "password": password}, headers={"origin": origin})

    update_file = tmp_path / "update-waits"
    update_file.write_text("1")
    notice = ("A newer version of the board exists. Stop the board, run .venv/bin/gemba update in its folder, "
              "and start it again.")
    owner_page = owner.get("/work/999999").text
    assert f'<p role="status"><strong>{notice}</strong></p>' in owner_page
    assert notice not in viewer.get("/work/999999").text

    update_file.write_text("0")
    assert notice not in owner.get("/work/999999").text
    update_file.unlink()
    assert notice not in owner.get("/work/999999").text


def test_the_departments_data_counts_the_waiting_work_of_a_department(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    ledger, access = app.state.ledger, app.state.access
    access.enroll("owner", password_hash("long test password"), "P", "owner")
    ledger.capture("P", "planner", "capture", "Build it")

    owner = TestClient(app, base_url=origin)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": origin})
    data = owner.get("/api/departments").json()

    assert data["departments"][0] == {"role": "planning", "holds": 0, "waiting": 1, "slots": None, "approved": None,
                                      "request": None, "note": "", "noted_at": ""}


def test_a_reader_without_a_session_or_without_the_project_gets_the_sign_in_page_and_no_data(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    app.state.access.enroll("viewer", password_hash("long test password"), "P", "viewer", int(time.time()) + 600)
    viewer = TestClient(app, base_url=origin, follow_redirects=False)
    viewer.post("/login", data={"name": "viewer", "password": "long test password"}, headers={"origin": origin})
    script = re.search(r'src="(/ui/assets/[^"]+\.js)"', viewer.get("/departments").text)[1]
    stranger = TestClient(app, base_url=origin, follow_redirects=False)

    app.state.access.revoke("viewer", "P")

    for reader in (viewer, stranger):
        for path in ("/api/shell", "/api/departments", "/api/floor", "/api/roadmap", "/departments", "/", "/roadmap", script):
            answer = reader.get(path)
            assert (answer.status_code, answer.headers["location"], answer.text) == (303, "/login", ""), path


def test_a_moved_page_is_the_bundle_document_and_the_browser_keeps_the_bundle_files(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    owner = TestClient(app, base_url=origin)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": origin})

    page = owner.get("/departments")
    assert page.text == (REPO / "gemba/pages/dist/index.html").read_text()
    assert page.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in page.headers["content-security-policy"]
    # The policy allows a script only as a file of the board, so the document has one script and it names a file.
    scripts = re.findall(r"<script[^>]*>", page.text)
    assert len(scripts) == 1 and ' src="/ui/assets/' in scripts[0]

    for file in re.findall(r'(?:src|href)="(/ui/assets/[^"]+)"', page.text):
        answer = owner.get(file)
        assert answer.status_code == 200, file
        # The name of a bundle file changes when its content changes.
        assert answer.headers["cache-control"] == "private, max-age=31536000, immutable"
        assert "script-src 'self'" in answer.headers["content-security-policy"]
    missing = owner.get("/ui/assets/missing.js")
    assert (missing.status_code, missing.headers["cache-control"]) == (404, "no-store")

    # The document names the reader's theme, so that the browser paints the empty page in it before React draws.
    assert '<meta name="color-scheme" content="light dark">' in page.text
    app.state.access.set_personal_settings("owner", "dark", "comfortable", "UTC")
    assert '<meta name="color-scheme" content="dark">' in owner.get("/departments").text


def test_the_typescript_types_are_the_current_output_of_make_types():
    made = subprocess.run([sys.executable, UI / "make_types.py"], capture_output=True, text=True, check=True).stdout
    assert (UI / "src/api.ts").read_text() == made


def test_the_agents_data_lists_the_sessions_the_background_agents_and_the_jobs(tmp_path):
    origin = "https://board.example.test"
    app = create_app(root=tmp_path, project="P", origin=origin)
    ledger, access = app.state.ledger, app.state.access
    access.enroll("owner", password_hash("long test password"), "P", "owner")
    access.enroll("viewer", password_hash("long test password"), "P", "viewer", int(time.time()) + 600)
    work_id = ledger.capture("P", "planner", "capture", "Build it")["id"]
    with closing(ledger._connect()) as db, db:
        db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,started_at,updated_at) "
                   "VALUES('P',?,'gf-1-plan','plan','claude','needs_you','2026-12-01T10:00:00+00:00','2026-12-01T10:05:00+00:00')",
                   (work_id,))
    jobs.run_job(tmp_path, origin, "notices", lambda data, origin: None)

    owner = TestClient(app, base_url=origin)
    owner.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": origin})
    data = owner.get("/api/agents").json()

    assert data["sessions"] == [{"work_id": work_id, "name": "gf-1-plan", "stage": "plan", "tool": "claude",
                                 "model": "The usual model of the tool",
                                 "state": "Needs you", "open": True, "started": "2026 Dec 1, 10:00 AM UTC",
                                 "changed": "2026 Dec 1, 10:05 AM UTC"}]
    # A new board: no tool is found yet and the Factory QA Agent is off. Each row tells the next step.
    assert [(agent["name"], agent["state"], agent["link"]) for agent in data["background"]] == [
        ("Factory lead", "Needs OpenCode", None), ("Factory QA Agent", "Off", "/operations#settings-limits")]
    autopilot_job, notices_job, _, _, _ = data["jobs"]
    assert autopilot_job == {"name": "autopilot", "every": "1 min", "last_run": None, "result": None}
    assert (notices_job["every"], notices_job["result"]) == ("5 min", "ok")

    viewer = TestClient(app, base_url=origin)
    viewer.post("/login", data={"name": "viewer", "password": "long test password"}, headers={"origin": origin})
    assert viewer.get("/api/agents").status_code == 403
