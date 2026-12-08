import base64
import io
import time
import zipfile

from fastapi.testclient import TestClient

from gemba.accounts.access import password_hash
from gemba.agents.autopilot import HostError
from gemba.pages.web import create_app

ORIGIN = "http://localhost:8080"


class AgentMachine:
    """Stands for the machine that runs the agents: what gemba-session files and plan-file do."""

    def __init__(self):
        self.requests, self.plan_files = [], {}
        self.raw = b""  # the bytes of the file that the page asks for

    def files(self, repository, branch, action, **request):
        self.requests.append((repository, branch, action, request))
        if action == "list":
            return {"copies": [{"name": "github", "commit": "abc1234", "ahead": 0, "changed": 0}], "copy": "github",
                    "files": ["README.md", "app/main.py"], "changed": [],
                    "commits": [{"id": "abc1234" * 5 + "abcde", "parents": [], "refs": ["HEAD", "origin/dev"], "author": "maria", "date": "2026-12-01T10:00:00+00:00",
                                 "subject": "first", "local": False}]}
        if action == "raw":
            return {"data": base64.b64encode(self.raw).decode()}
        if action == "read":
            return {"text": "# Title\n\nSome **bold** text.", "before": "# Title\n", "binary": False, "too_large": False}
        if request["path"] == "protected.md":
            raise HostError("GitHub refused the change, and the board took it back.")
        return {"saved": "github"}

    def plan_file(self, upload, name, content):
        self.plan_files[name] = (upload, content)


def owner_board(tmp_path):
    """A board with a repository whose owner is signed in. Returns the app, the client, the machine and the token
    that each form carries."""
    app = create_app(root=tmp_path, project="P", origin=ORIGIN)
    app.state.workflow.register_project("P", "admin", "register", revision=1, steward="owner", repos=["octocat/hello"], hosts=[])
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    app.state.factory_host = machine = AgentMachine()
    client = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    client.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": ORIGIN})
    return app, client, machine, client.get("/api/shell").json()["csrf"]


def test_the_code_page_shows_the_copies_the_files_and_a_markdown_file_formatted(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)

    page = client.get("/api/code", params={"path": "README.md"}).json()

    assert (page["repository"], page["shown"], page["files"]) == ("octocat/hello", "github", ["README.md", "app/main.py"])
    assert page["file"]["text"].startswith("# Title") and "<strong>bold</strong>" in page["file"]["html"]
    # A file that is not Markdown comes as text only.
    assert client.get("/api/code", params={"path": "app/main.py"}).json()["file"]["html"] is None
    # The text on GitHub comes with the file, so the page can show the difference.
    assert page["file"]["before"] == "# Title\n"
    # The page gets the commits of the copy. A commit in the address goes to the machine with each request.
    assert page["commits"][0]["subject"] == "first" and page["commit"] == ""
    client.get("/api/code", params={"path": "README.md", "commit": "abc1234"})
    assert [request[3] for request in machine.requests[-2:]] == [
        {"copy": "", "commit": "abc1234"}, {"copy": "github", "path": "README.md", "commit": "abc1234"}]


def test_the_preview_formats_the_typed_markdown_and_changes_nothing(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)

    preview = client.post("/api/code/preview", data={"text": "A **new** line <script>"}, headers={"origin": ORIGIN})

    assert "<strong>new</strong>" in preview.json()["html"] and "<script>" not in preview.json()["html"]
    assert machine.requests == []


def test_a_save_goes_to_the_machine_with_the_name_of_the_account(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)
    form = {"csrf": csrf, "key": "save-1", "copy": "github", "path": "README.md", "text": "# New\n"}

    saved = client.post("/api/code/save", data=form, headers={"origin": ORIGIN})

    assert saved.json() == {"saved": "github"}
    assert machine.requests[-1] == ("octocat/hello", "dev", "save",
                                    {"copy": "github", "path": "README.md", "text": "# New\n", "author": "owner"})
    # The reason of a refused save reaches the page.
    refused = client.post("/api/code/save", data=dict(form, path="protected.md"), headers={"origin": ORIGIN, "accept": "application/json"})
    assert refused.status_code == 409 and "GitHub refused the change" in refused.json()["detail"]


def test_an_uploaded_plan_puts_its_files_on_the_machine_and_adds_one_work_item(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)

    done = client.post("/plans", data={"csrf": csrf, "key": "plan-1", "note": "Start with the sign-in."},
                       files=[("files", ("Road map (v2).docx", b"docx bytes")), ("files", ("screen.png", b"png bytes"))],
                       headers={"origin": ORIGIN})

    assert done.status_code == 303 and done.headers["location"] == "/plans"
    # The names are safe for a path, and the content is the same.
    assert set(machine.plan_files) == {"Road-map-v2-.docx", "screen.png"}
    upload, content = machine.plan_files["screen.png"]
    assert content == b"png bytes"
    work = app.state.ledger.list_work("P")[0]
    assert work["title"] == "Plan: Road map (v2).docx"
    assert f"~/gemba-plans/{upload}" in work["detail"] and "- Road-map-v2-.docx" in work["detail"]
    assert "Note of the owner: Start with the sign-in." in work["detail"]
    assert [plan["id"] for plan in client.get("/api/plans").json()["plans"]] == [work["id"]]


def test_a_viewer_cannot_read_the_code_or_upload_a_plan(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)
    app.state.access.enroll("viewer", password_hash("long test password"), "P", "viewer", int(time.time()) + 600)
    viewer = TestClient(app, base_url=ORIGIN, follow_redirects=False)
    viewer.post("/login", data={"name": "viewer", "password": "long test password"}, headers={"origin": ORIGIN})
    assert viewer.get("/api/code").status_code == 403 and viewer.get("/api/plans").status_code == 403
    assert machine.requests == []


def test_a_picture_comes_with_its_bytes_and_cannot_run_as_a_page_of_the_board(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)
    machine.raw = b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>"

    assert client.get("/api/code", params={"path": "logo.svg"}).json()["file"]["kind"] == "image"
    picture = client.get("/api/code/raw", params={"path": "logo.svg"})

    assert picture.content == machine.raw and picture.headers["content-type"] == "image/svg+xml"
    # The browser shows the picture and runs no script of it.
    assert "sandbox" in picture.headers["content-security-policy"] and picture.headers["x-content-type-options"] == "nosniff"
    # The frame of a PDF needs the viewer of the browser, which does not work in a sandbox.
    assert "sandbox" not in client.get("/api/code/raw", params={"path": "plan.pdf"}).headers["content-security-policy"]
    # A file of another kind does not come this way: the browser could run it.
    assert client.get("/api/code/raw", params={"path": "page.html"}).status_code == 415


def test_a_word_document_shows_its_text_and_headings_as_safe_html(tmp_path):
    app, client, machine, csrf = owner_board(tmp_path)
    w = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
    document = io.BytesIO()
    with zipfile.ZipFile(document, "w") as archive:
        archive.writestr("word/document.xml", f"""<w:document {w}><w:body>
            <w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>The plan</w:t></w:r></w:p>
            <w:p><w:r><w:t>First </w:t></w:r><w:r><w:t>step &lt;b&gt;</w:t></w:r></w:p></w:body></w:document>""")
    machine.raw = document.getvalue()

    file = client.get("/api/code", params={"path": "docs/plan.docx"}).json()["file"]

    assert (file["kind"], file["html"]) == ("document", "<h2>The plan</h2><p>First step &lt;b&gt;</p>")
    # A file that is not a document gives a message, not an error.
    machine.raw = b"not a document"
    assert "cannot read" in client.get("/api/code", params={"path": "docs/plan.docx"}).json()["file"]["html"]
