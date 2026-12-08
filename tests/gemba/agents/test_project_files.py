import json
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPT = Path(__file__).resolve().parents[3] / "gemba/agents/agent_host/project_files.py"


def git(folder, *words):
    return subprocess.run(["git", "-C", str(folder), "-c", "user.name=t", "-c", "user.email=t@example.com", *words],
                          check=True, capture_output=True, text=True).stdout


@pytest.fixture
def machine(tmp_path):
    """A stand-in for GitHub (a bare repository), the copy of the project and the worktree of the session gf-1.
    Returns a function that asks project_files.py and the folder of the stand-in for GitHub."""
    github, checkout = tmp_path / "github.git", tmp_path / "checkout"
    project, worktrees = tmp_path / "project", tmp_path / "worktrees"
    git(tmp_path, "init", "-q", "--bare", "-b", "main", str(github))
    git(tmp_path, "clone", "-q", str(github), str(checkout))
    (checkout / "README.md").write_text("# Title\n")
    git(checkout, "add", "."), git(checkout, "commit", "-q", "-m", "first"), git(checkout, "push", "-q", "origin", "HEAD:main")
    git(checkout, "worktree", "add", "-q", "--detach", str(project), "origin/main")
    git(checkout, "worktree", "add", "-q", "-b", "gf-1", str(worktrees / "gf-1"), "origin/main")

    def ask(verb, **request):
        done = subprocess.run([sys.executable, "-I", str(SCRIPT), verb, str(project), str(worktrees), "main"],
                              input=json.dumps(request), capture_output=True, text=True)
        return json.loads(done.stdout) if done.returncode == 0 else done.stderr.strip()

    return ask, github


def test_the_list_names_each_copy_and_the_files_that_github_does_not_have(machine, tmp_path):
    ask, github = machine
    (tmp_path / "worktrees/gf-1/new.py").write_text("print(1)\n")

    on_github, local = ask("list"), ask("list", copy="gf-1")

    assert [c["name"] for c in on_github["copies"]] == ["github", "gf-1"]
    assert (on_github["copy"], on_github["files"], on_github["changed"]) == ("github", ["README.md"], [])
    assert (local["files"], local["changed"]) == (["README.md", "new.py"], ["new.py"])
    assert local["copies"][1]["changed"] == 1


def test_a_save_in_the_copy_of_github_is_one_pushed_commit(machine):
    ask, github = machine
    assert ask("save", path="README.md", text="# New title\n", author="maria") == {"saved": "github"}
    assert git(github, "log", "-1", "--format=%an %s", "main").strip() == "maria Edit README.md on the board"
    assert ask("read", path="README.md")["text"] == "# New title\n"
    assert ask("list")["copies"][0]["ahead"] == 0  # the copy is the same as GitHub again


def test_a_save_that_github_refuses_is_taken_back(machine):
    ask, github = machine
    (github / "hooks/pre-receive").write_text("#!/bin/sh\necho protected >&2\nexit 1\n")
    (github / "hooks/pre-receive").chmod(0o755)
    assert ask("save", path="README.md", text="# Refused\n", author="maria").startswith("GitHub refused the change")
    assert ask("read", path="README.md")["text"] == "# Title\n"


def test_a_save_to_a_protected_work_branch_goes_to_a_branch_of_its_own(machine):
    ask, github = machine
    # This stand-in for GitHub refuses a push to the branch main only, as a rule for pull requests does.
    (github / "hooks/pre-receive").write_text('#!/bin/sh\nwhile read old new ref; do [ "$ref" != refs/heads/main ] || exit 1; done\n')
    (github / "hooks/pre-receive").chmod(0o755)

    saved = ask("save", path="README.md", text="# By pull request\n", author="maria")

    assert (saved["saved"], saved["title"], saved["author"]) == ("branch", "Edit README.md on the board", "maria")
    assert git(github, "show", f"{saved['branch']}:README.md") == "# By pull request\n"
    # The work branch and the copy are as before, until the pull request is merged.
    assert git(github, "show", "main:README.md") == "# Title\n" and ask("read", path="README.md")["text"] == "# Title\n"


def test_a_save_in_the_worktree_of_a_session_stays_local(machine, tmp_path):
    ask, github = machine
    assert ask("save", copy="gf-1", path="docs/note.md", text="local\n", author="maria") == {"saved": "local"}
    assert ask("list", copy="gf-1")["changed"] == ["docs/note.md"]
    # A read gives the text of the copy and the text on GitHub: a new file has no text there.
    (tmp_path / "worktrees/gf-1/README.md").write_text("# Local title\n")
    assert ask("read", copy="gf-1", path="README.md") == {"text": "# Local title\n", "before": "# Title\n", "binary": False, "too_large": False}
    assert ask("read", copy="gf-1", path="docs/note.md")["before"] == ""


def test_a_commit_shows_the_files_that_it_changed_and_each_file_before_and_after(machine, tmp_path):
    ask, github = machine
    session = tmp_path / "worktrees/gf-1"
    (session / "README.md").write_text("# Second title\n")
    (session / "new.py").write_text("print(1)\n")
    git(session, "add", "."), git(session, "commit", "-q", "-m", "second")

    newest, first = ask("list", copy="gf-1")["commits"]

    # The newest commit is first. Only the commit that GitHub does not have is local.
    assert [(c["subject"], c["author"], c["local"]) for c in (newest, first)] == [("second", "t", True), ("first", "t", False)]
    # The graph of the page needs the commit before each commit and the branches that point at each commit.
    assert (newest["parents"], first["parents"]) == ([first["id"]], [])
    assert (newest["refs"], first["refs"]) == (["gf-1"], ["origin/main", "main"])
    # The copy of GitHub shows the branch of the session too, so the reader sees where it leaves the work branch.
    assert [c["subject"] for c in ask("list")["commits"]] == ["second", "first"]
    assert ask("list", copy="gf-1", commit=newest["id"])["files"] == ["README.md", "new.py"]
    changed = ask("read", copy="gf-1", commit=newest["id"], path="README.md")
    assert (changed["text"], changed["before"]) == ("# Second title\n", "# Title\n")
    # A file that the commit added has no text before. The first commit has no commit before it.
    assert ask("read", copy="gf-1", commit=newest["id"], path="new.py")["before"] == ""
    assert ask("read", copy="gf-1", commit=first["id"], path="README.md") == {
        "text": "# Title\n", "before": "", "binary": False, "too_large": False}
    assert ask("list", commit="--output=/tmp/x") == "This is not the id of a commit."
    # The bytes of a file come in base64, now and in a commit.
    assert ask("raw", copy="gf-1", path="new.py") == {"data": "cHJpbnQoMSkK"}
    assert ask("raw", copy="gf-1", path="README.md", commit=first["id"]) == {"data": "IyBUaXRsZQo="}
    assert git(github, "log", "--format=%s", "main").strip() == "first"


def test_a_path_outside_the_copy_is_refused(machine):
    ask, github = machine
    for path in ("../checkout/README.md", ".git/config", "/etc/hosts"):
        assert ask("read", path=path) == "This path is not a file of the project.", path
        assert ask("save", path=path, text="x", author="maria") == "This path is not a file of the project.", path
