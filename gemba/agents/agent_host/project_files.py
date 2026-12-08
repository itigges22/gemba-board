"""The files of a project on the agent machine, for the Code page of the board (gemba-session files).

A project has copies of its repository on this machine:

- "github": the copy of the work branch as it is on GitHub (gemba-session pull). A save here makes one commit and
  pushes it to the work branch, so the copy and GitHub stay the same.
- One copy for each agent session, with the name of the session (gf-12): its worktree. The work there is local
  until the board publishes the pull request. A save here only writes the file.

Call: project_files.py <list|read|save> <project copy> <folder of the worktrees> <work branch>
The request is one JSON object on stdin. The answer is one JSON object on stdout.
"""
import json
from pathlib import Path
import re
import subprocess
import sys

TEXT_LIMIT = 1024 * 1024  # the page shows and saves a file up to this size
MOST_COMMITS = 200  # the page shows this number of the newest commits


def git(folder, *words, check=True):
    done = subprocess.run(["git", "-C", str(folder), *words], capture_output=True, text=True)
    if check and done.returncode:
        sys.exit(done.stderr.strip() or f"git {words[0]} failed")
    return done.stdout


def copies(project, worktrees, branch):
    """Each copy of the project that exists: the name, the folder, the newest commit, the commits that the work
    branch on GitHub does not have, and the files with a change that no commit holds."""
    found = []
    for name, folder in [("github", project)] + sorted((w.name, w) for w in worktrees.glob("gf-*")):
        # A worktree of another repository is not a copy of this project.
        if not folder.is_dir() or git(folder, "rev-parse", "--git-common-dir", check=False) != git(
                project, "rev-parse", "--git-common-dir", check=False):
            continue
        found.append({"name": name, "folder": folder,
                      "commit": git(folder, "rev-parse", "--short", "HEAD").strip(),
                      "ahead": int(git(folder, "rev-list", "--count", f"origin/{branch}..HEAD")),
                      "changed": len(git(folder, "status", "--porcelain").splitlines())})
    return found


def folder_of(request, project, worktrees, branch):
    """The folder of the copy that the request names. The name must be one that copies() found."""
    for copy in copies(project, worktrees, branch):
        if copy["name"] == request.get("copy", "github"):
            return copy["folder"]
    sys.exit("This copy of the project does not exist. Pull the project, or choose another copy.")


def file_of(folder, path):
    """The file of the copy at `path`. A path that leaves the copy, or that goes into the folder .git, is refused."""
    file = (folder / path).resolve()
    if folder.resolve() not in file.parents or ".git" in file.relative_to(folder.resolve()).parts:
        sys.exit("This path is not a file of the project.")
    return file


def commit_of(request):
    """The commit that the request names, or "" for the files as they are now. Only the id of a commit is accepted."""
    commit = request.get("commit", "")
    if commit and not re.fullmatch(r"[0-9a-f]{7,40}", commit):
        sys.exit("This is not the id of a commit.")
    return commit


def commits(folder, branch):
    """The newest commits of the copy, the newest first. `local` is true for a commit that the work branch on GitHub
    does not have."""
    local = set(git(folder, "rev-list", f"origin/{branch}..HEAD").split())
    lines = git(folder, "log", f"-{MOST_COMMITS}", "--format=%H%x1f%an%x1f%aI%x1f%s").splitlines()
    return [{"id": commit, "author": author, "date": date, "subject": subject, "local": commit in local}
            for commit, author, date, subject in (line.split("\x1f") for line in lines)]


def files_now(folder, branch):
    """The files of the copy as they are now, and the files that differ from the work branch on GitHub."""
    files = git(folder, "ls-files", "-z", "--cached", "--others", "--exclude-standard").split("\0")
    changed = set(git(folder, "diff", "--name-only", "-z", f"origin/{branch}").split("\0"))
    changed |= set(git(folder, "ls-files", "-z", "--others", "--exclude-standard").split("\0"))
    return {"files": sorted(f for f in files if f and (folder / f).is_file()), "changed": sorted(changed - {""})}


def list_files(request, project, worktrees, branch):
    """Each copy, and the commits and the files of the chosen copy. `changed` holds the files of a commit or of a
    change that the work branch on GitHub does not have. With a commit in the request, `files` and `changed` hold
    the files that this commit changed."""
    found = copies(project, worktrees, branch)
    if not found:
        return {"copies": [], "copy": "", "files": [], "changed": [], "commits": []}
    chosen = next((c for c in found if c["name"] == request.get("copy")), found[0])
    folder = chosen["folder"]
    page = {"copies": [{k: v for k, v in c.items() if k != "folder"} for c in found], "copy": chosen["name"],
            "commits": commits(folder, branch)}
    if commit_of(request):
        files = git(folder, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit_of(request))
        return {**page, "files": sorted(set(files.split("\0")) - {""}), "changed": []}
    return {**page, **files_now(folder, branch)}


def version(folder, commit, path):
    """The bytes of the file in this commit, or b"" when the commit does not have the file."""
    return subprocess.run(["git", "-C", str(folder), "show", f"{commit}:{path}"], capture_output=True).stdout[:TEXT_LIMIT + 1]


def read_file(request, project, worktrees, branch):
    """The text of the file in this copy, and in `before` the text that the page compares it with: its text on the
    work branch on GitHub. With a commit in the request: the text of the file in that commit, and in `before` its
    text in the commit before. A file that is not there has the text ""."""
    folder = folder_of(request, project, worktrees, branch)
    file = file_of(folder, request["path"])
    path = file.relative_to(folder.resolve()).as_posix()
    commit = commit_of(request)
    if commit:
        data, before = version(folder, commit, path), version(folder, f"{commit}^", path)
    elif file.is_file():
        data, before = file.read_bytes()[:TEXT_LIMIT + 1], version(folder, f"origin/{branch}", path)
    else:
        sys.exit("This file does not exist in this copy.")
    try:
        return {"text": data.decode(), "before": before[:TEXT_LIMIT].decode(), "binary": False,
                "too_large": len(data) > TEXT_LIMIT}
    except UnicodeDecodeError:
        return {"text": "", "before": "", "binary": True, "too_large": False}


def save_file(request, project, worktrees, branch):
    folder = folder_of(request, project, worktrees, branch)
    file = file_of(folder, request["path"])
    if len(request["text"].encode()) > TEXT_LIMIT:
        sys.exit("The file is too large to save from the board.")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(request["text"])
    if folder != project:
        return {"saved": "local"}
    # The copy of GitHub must stay the same as GitHub: one commit, pushed at once. A push that GitHub refuses, for
    # example to a protected branch, takes the change back.
    author = request.get("author", "board")
    git(folder, "add", "--", request["path"])
    if not git(folder, "status", "--porcelain"):
        return {"saved": "no change"}
    git(folder, "-c", f"user.name={author}", "-c", f"user.email={author}@users.noreply.gemba.invalid", "commit", "-q",
        "-m", f"Edit {request['path']} on the board")
    pushed = subprocess.run(["git", "-C", str(folder), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"],
                            capture_output=True, text=True)
    if pushed.returncode:
        git(folder, "reset", "-q", "--hard", f"origin/{branch}")
        sys.exit("GitHub refused the change, and the board took it back. " + pushed.stderr.strip()[-200:])
    git(folder, "fetch", "-q", "origin")
    return {"saved": "github"}


if __name__ == "__main__":
    verb, project, worktrees, branch = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    answer = {"list": list_files, "read": read_file, "save": save_file}[verb](json.loads(sys.stdin.read() or "{}"),
                                                                             project, worktrees, branch)
    print(json.dumps(answer))
