"""The files of a project on the agent machine, for the Code page of the board (gemba-session files).

A project has copies of its repository on this machine:

- "github": the copy of the work branch as it is on GitHub (gemba-session pull). A save here makes one commit and
  pushes it to the work branch, so the copy and GitHub stay the same. When GitHub does not allow a push to the work
  branch, the commit goes to a branch board-edit/<commit>, and gemba-session opens a pull request for it.
- One copy for each agent session, with the name of the session (gf-12): its worktree. The work there is local
  until the board publishes the pull request. A save here only writes the file.

Call: project_files.py <list|read|raw|save> <project copy> <folder of the worktrees> <work branch>
The request is one JSON object on stdin. The answer is one JSON object on stdout.
"""
import base64
import json
from pathlib import Path
import re
import subprocess
import sys

TEXT_LIMIT = 1024 * 1024  # the page shows and saves a file up to this size
RAW_LIMIT = 20 * 1024 * 1024  # the page shows a picture, a PDF or a document up to this size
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


def commits(folder):
    """The newest commits of the copy and of each branch, the newest first, for the commit graph of the page.
    `parents` joins a commit to the commits before it. `refs` holds the names that point at the commit: a branch on
    GitHub (origin/dev), a local branch (gf-12) or "HEAD" for the commit of this copy. `local` is true for a commit
    that no branch on GitHub has."""
    local = set(git(folder, "rev-list", "HEAD", "--branches", "--not", "--remotes").split())
    lines = git(folder, "log", f"-{MOST_COMMITS}", "--date-order", "HEAD", "--branches", "--remotes",
                "--format=%H%x1f%P%x1f%D%x1f%an%x1f%aI%x1f%s").splitlines()
    found = []
    for commit, parents, refs, author, date, subject in (line.split("\x1f") for line in lines):
        names = [name.removeprefix("HEAD -> ") for name in refs.split(", ") if name and not name.endswith("/HEAD")]
        found.append({"id": commit, "parents": parents.split(), "refs": names, "author": author, "date": date,
                      "subject": subject, "local": commit in local})
    return found


def files_of_commit(folder, commit):
    """The files that the commit changed, compared with the commit before it. For a merge, that is its first parent."""
    if subprocess.run(["git", "-C", str(folder), "rev-parse", "-q", "--verify", f"{commit}^"], capture_output=True).returncode:
        files = git(folder, "diff-tree", "--root", "--no-commit-id", "--name-only", "-r", "-z", commit)  # the first commit
    else:
        files = git(folder, "diff", "--name-only", "-z", f"{commit}^", commit)
    return sorted(set(files.split("\0")) - {""})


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
            "commits": commits(folder)}
    if commit_of(request):
        return {**page, "files": files_of_commit(folder, commit_of(request)), "changed": []}
    return {**page, **files_now(folder, branch)}


def version(folder, commit, path, limit=TEXT_LIMIT):
    """The bytes of the file in this commit, or b"" when the commit does not have the file."""
    return subprocess.run(["git", "-C", str(folder), "show", f"{commit}:{path}"], capture_output=True).stdout[:limit + 1]


def raw_file(request, project, worktrees, branch):
    """The bytes of the file in base64, for a picture, a PDF or a document. With a commit: the file in that commit."""
    folder = folder_of(request, project, worktrees, branch)
    file = file_of(folder, request["path"])
    if commit_of(request):
        data = version(folder, commit_of(request), file.relative_to(folder.resolve()).as_posix(), RAW_LIMIT)
    elif file.is_file():
        data = file.read_bytes()[:RAW_LIMIT + 1]
    else:
        sys.exit("This file does not exist in this copy.")
    if len(data) > RAW_LIMIT:
        sys.exit("This file is larger than 20 MB. The page does not show it.")
    return {"data": base64.b64encode(data).decode()}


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
    # The copy of GitHub must stay the same as GitHub: one commit, pushed at once. When GitHub refuses the push, for
    # example to a protected branch, the commit goes to a branch of its own, and gemba-session opens a pull request
    # for it. The copy then goes back to the work branch.
    author = request.get("author", "board")
    git(folder, "add", "--", request["path"])
    if not git(folder, "status", "--porcelain"):
        return {"saved": "no change"}
    git(folder, "-c", f"user.name={author}", "-c", f"user.email={author}@users.noreply.gemba.invalid", "commit", "-q",
        "-m", f"Edit {request['path']} on the board")
    pushed = subprocess.run(["git", "-C", str(folder), "push", "-q", "origin", f"HEAD:refs/heads/{branch}"],
                            capture_output=True, text=True)
    if not pushed.returncode:
        git(folder, "fetch", "-q", "origin")
        return {"saved": "github"}
    edit = "board-edit/" + git(folder, "rev-parse", "--short=10", "HEAD").strip()
    pushed = subprocess.run(["git", "-C", str(folder), "push", "-q", "origin", f"HEAD:refs/heads/{edit}"],
                            capture_output=True, text=True)
    git(folder, "reset", "-q", "--hard", f"origin/{branch}")
    if pushed.returncode:
        sys.exit("GitHub refused the change, and the board took it back. " + pushed.stderr.strip()[-200:])
    return {"saved": "branch", "branch": edit, "title": f"Edit {request['path']} on the board", "author": author}


if __name__ == "__main__":
    verb, project, worktrees, branch = sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4]
    answer = {"list": list_files, "read": read_file, "raw": raw_file, "save": save_file}[verb](json.loads(sys.stdin.read() or "{}"),
                                                                             project, worktrees, branch)
    print(json.dumps(answer))
