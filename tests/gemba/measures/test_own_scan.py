import base64
from contextlib import closing
import io
import tarfile

from fastapi.testclient import TestClient

from gemba.accounts.access import password_hash
from gemba.measures import own_scan
from gemba.pages.web import create_app

ORIGIN = "http://localhost:8080"
SIMPLE = "def simple():\n    return 1\n"
# Eleven "if" give the function 12 paths, which is above the limit of 10.
HARD = "def hard(x):\n" + "".join(f"    if x == {n}:\n        return {n}\n" for n in range(11)) + "    return 0\n"
COMMIT = "a" * 40


def archive(files, commit=COMMIT):
    """A .tar.gz as the host of the repository sends it: one top folder with the commit at the end of its name."""
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for path, text in files.items():
            member = tarfile.TarInfo(f"octocat-hello-{commit}/{path}")
            member.size = len(text.encode())
            tar.addfile(member, io.BytesIO(text.encode()))
    return data.getvalue()


class AgentMachine:
    def __init__(self, files):
        self.files, self.commit, self.sent = files, COMMIT, 0

    def check(self, repository, branch):
        return {"forge": {"commit": self.commit}}

    def source(self, repository, branch):
        self.sent += 1
        return base64.b64encode(archive(self.files, self.commit)).decode()


def test_the_measure_counts_the_lines_and_the_paths_of_each_file():
    report = own_scan.measure(archive({"app/simple.py": SIMPLE, "app/hard.py": HARD}), "octocat/hello", "main", "2026-12-08T00:00:00+00:00")

    assert report["revision"] == COMMIT
    assert report["metrics"] == {"ncloc": 26, "complexity": 13, "functions": 2, "complex_functions": 1}
    # The file with the most paths is first.
    assert report["files"] == [{"path": "app/hard.py", "cyclomatic": 12, "cognitive": None},
                               {"path": "app/simple.py", "cyclomatic": 1, "cognitive": None}]


def test_a_branch_with_no_new_commit_keeps_its_report(tmp_path):
    app = create_app(root=tmp_path, project="P", origin=ORIGIN)
    machine = AgentMachine({"simple.py": SIMPLE})
    with closing(app.state.ledger._connect()) as db:
        own_scan.refresh(db, machine, "P", "octocat/hello", "main", "2026-12-08T00:00:00+00:00")
        own_scan.refresh(db, machine, "P", "octocat/hello", "main", "2026-12-09T00:00:00+00:00")
        assert own_scan.latest(db, "P")["analysis_at"] == "2026-12-08T00:00:00+00:00"
        assert machine.sent == 1  # the board got the files one time only

        machine.commit = "b" * 40
        own_scan.refresh(db, machine, "P", "octocat/hello", "main", "2026-12-09T00:00:00+00:00")
        assert own_scan.latest(db, "P")["revision"] == "b" * 40


def test_the_quality_page_shows_the_own_measure_of_a_project_with_no_scan_service(tmp_path):
    app = create_app(root=tmp_path, project="P", origin=ORIGIN)
    app.state.access.enroll("owner", password_hash("long test password"), "P", "owner")
    client = TestClient(app, base_url=ORIGIN)
    client.post("/login", data={"name": "owner", "password": "long test password"}, headers={"origin": ORIGIN})
    with closing(app.state.ledger._connect()) as db:
        own_scan.refresh(db, AgentMachine({"app/simple.py": SIMPLE, "app/hard.py": HARD}), "P", "octocat/hello", "main",
                         "2026-12-08T00:00:00+00:00")

    page = client.get("/api/measures/quality").json()

    assert [(bar["name"], bar["value"]) for bar in page["hardest"]["bars"]] == [("app/hard.py", 12), ("app/simple.py", 1)]
    measures = next(table for table in page["records"] if table["title"] == "Code scan: all measures")
    assert ["Functions with more than 10 paths to test", "1"] in measures["rows"]
    assert ["Complexity: effort to read", "Not reported"] in measures["rows"]
    assert page["files"]["metric"] == "cyclomatic" and page["files"]["rows"][0]["name"] == "app/"


def test_a_python_with_no_filter_still_keeps_each_file_inside_the_folder(tmp_path, monkeypatch):
    # Python 3.11.2 of Debian 12 and Raspberry Pi OS has no extraction filter.
    monkeypatch.setattr(own_scan, "HAS_FILTER", False)
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name in ("top/app.py", "../outside.py"):
            member = tarfile.TarInfo(name)
            member.size = 2
            tar.addfile(member, io.BytesIO(b"x\n"))
        link = tarfile.TarInfo("top/link")
        link.type, link.linkname = tarfile.SYMTYPE, "/etc/hosts"
        tar.addfile(link)
    folder = tmp_path / "files"
    folder.mkdir()

    data.seek(0)
    with tarfile.open(fileobj=data, mode="r:gz") as tar:
        own_scan.extract(tar, folder)

    assert sorted(path.name for path in tmp_path.rglob("*") if not path.is_dir()) == ["app.py"]
