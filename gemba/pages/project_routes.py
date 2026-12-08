"""The routes of the pages about the project's own files: Code and Plans.

Code shows the copies of the repository on the agent machine (agent_host/project_files.py): the copy of the work
branch as it is on GitHub, and the worktree of each agent session. Plans takes the files of a plan from the owner,
puts them on the agent machine and adds one work item, so that a plan session reads them and asks its questions.
"""
import base64
import re
import secrets
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from starlette.concurrency import run_in_threadpool

from gemba.agents.autopilot import HostError, agent_host
from gemba.pages import chat_format, file_views, page_api
from gemba.work.ledger import LedgerInvalid

router = APIRouter()
PLAN_ORIGIN = "board:plan/"
PLAN_FILES = 20  # the files of one upload
PLAN_TEXT = """The owner uploaded a plan on the page Plans of the board.

The files are on the agent machine, in the folder ~/gemba-plans/{upload}:
{files}

Note of the owner: {note}

Read each file before you plan. A .docx, .pptx or .xlsx file is a zip archive of XML files: unpack it in a temporary \
folder to read its text and its pictures. Look at each picture. Then ask the owner each question that the plan leaves \
open, and split the plan into work items that the factory can build."""


def host_of(request):
    return request.app.state.factory_host or agent_host(request.app.state.board.ledger, request.app.state.board.root)


@router.get("/code")
@router.get("/plans")
def project_page(request: Request):
    board = request.app.state.board
    board.actor(request, "operate")
    return board.react_page(request)


# ---- Code ----

@router.get("/api/code", response_model=page_api.Code)
async def api_code(request: Request, copy: str = "", path: str = "", commit: str = ""):
    """The copies of the project, the commits and files of the chosen copy and, with a path, one file. With a commit,
    the files are the files that the commit changed."""
    board = request.app.state.board
    board.actor(request, "operate")
    repository, branch = board.autopilot.target(request.state.project)
    page = {"repository": repository, "branch": branch, "copies": [], "shown": "", "commits": [], "commit": commit, "files": [], "changed": [],
            "path": path, "file": None, "error": None, "csrf": request.state.session["csrf"]}
    if not repository:
        return {**page, "error": "This project has no repository. Give it one on the Settings page."}
    host = host_of(request)
    try:
        listing = await run_in_threadpool(host.files, repository, branch, "list", copy=copy, commit=commit)
        page.update(copies=listing["copies"], shown=listing["copy"], commits=listing["commits"], files=listing["files"],
                    changed=listing["changed"])
        if path and page["copies"]:
            page["file"] = await run_in_threadpool(shown_file, host, repository, branch, page["shown"], path, commit)
    except (HostError, ValueError, OSError) as problem:
        page["error"] = f"The machine that runs the agents did not answer: {problem}"
    return page


def shown_file(host, repository, branch, copy, path, commit):
    """One file for the Code page: its text, how the page shows it, and for a Markdown file, a Word document or a
    slide deck its content as safe HTML."""
    file = host.files(repository, branch, "read", copy=copy, path=path, commit=commit)
    kind, html = file_views.kind_of(path)[0], None
    if path.lower().endswith(".md"):
        html = chat_format.formatted(file["text"])
    elif kind == "document":
        raw = host.files(repository, branch, "raw", copy=copy, path=path, commit=commit)
        html = file_views.document_html(path, base64.b64decode(raw["data"]))
    return {**file, "kind": kind, "html": html}


@router.get("/api/code/raw")
async def code_raw(request: Request, copy: str = "", path: str = "", commit: str = ""):
    """The bytes of a picture or a PDF of the project, for the Code page. The file comes from a repository, so the
    browser must not run it as a page of the board: no script, no request, and no other kind than its name says."""
    board = request.app.state.board
    board.actor(request, "operate")
    kind, media = file_views.kind_of(path)
    if not media:
        raise HTTPException(415, "The board shows only a picture or a PDF this way.")
    repository, branch = board.autopilot.target(request.state.project)
    try:
        raw = await run_in_threadpool(host_of(request).files, repository, branch, "raw", copy=copy, path=path, commit=commit)
    except (HostError, OSError) as problem:
        raise HTTPException(404, str(problem))
    # The PDF viewer of the browser does not work in a sandbox. A PDF runs no script of the board.
    policy = "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'self'" + ("" if kind == "pdf" else "; sandbox")
    return Response(base64.b64decode(raw["data"]), media_type=media, headers={"Content-Security-Policy": policy})


@router.post("/api/code/preview")
async def code_preview(request: Request):
    """The Markdown text of the form as HTML, for the preview beside the editor. The route changes nothing."""
    request.app.state.board.actor(request, "operate")
    return {"html": chat_format.formatted(str((await request.form()).get("text", "")))}


@router.post("/api/code/pull")
async def code_pull(request: Request):
    """Make the copy of the project the same as the work branch on GitHub."""
    board = request.app.state.board
    await board.write_form(request, "operate")
    repository, branch = board.autopilot.target(request.state.project)
    try:
        return {"commit": await run_in_threadpool(host_of(request).pull, repository, branch)}
    except (HostError, OSError) as problem:
        raise HTTPException(409, f"The pull failed: {problem}")


@router.post("/api/code/save")
async def code_save(request: Request):
    """Save one file. In the copy of GitHub, the save is one commit on the work branch, pushed at once."""
    board = request.app.state.board
    who, f = await board.write_form(request, "operate")
    repository, branch = board.autopilot.target(request.state.project)
    try:
        return await run_in_threadpool(lambda: host_of(request).files(
            repository, branch, "save", copy=str(f.get("copy", "")), path=str(f.get("path", "")),
            text=str(f.get("text", "")), author=who))
    except (HostError, OSError) as problem:
        raise HTTPException(409, str(problem))


# ---- Plans ----

@router.get("/api/plans", response_model=page_api.Plans)
def api_plans(request: Request):
    board = request.app.state.board
    board.actor(request, "operate")
    plans = [{"id": w["id"], "title": w["title"], "state": w["state"].replace("_", " ").capitalize(), "created_at": w["created_at"]}
             for w in board.ledger.list_work(request.state.project) if (w["origin"] or "").startswith(PLAN_ORIGIN)]
    return {"plans": plans, "csrf": request.state.session["csrf"], "key": secrets.token_urlsafe(20)}


def file_name(name):
    """The name of an uploaded file as the agent machine keeps it: only the characters of a usual file name."""
    name = re.sub(r"[^A-Za-z0-9._-]+", "-", name.rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip("-.")
    return name[:120] or "file"


def plan_form(f):
    """The files and the note of the form. Refuses a form with nothing in it, or with too many files."""
    files = [file for file in f.getlist("files") if getattr(file, "filename", "")]
    note = str(f.get("note", "")).strip()
    if not files and not note:
        raise HTTPException(400, "Choose one file or more, or write the plan in the note.")
    if len(files) > PLAN_FILES:
        raise HTTPException(400, f"Upload {PLAN_FILES} files or fewer at one time.")
    return files, note


async def put_plan_files(host, upload, files):
    """Put each file on the agent machine. Returns the names that the machine keeps them under."""
    names = []
    for file in files:
        # Two files with the same name get a number, so that the second does not replace the first.
        name = file_name(file.filename)
        if name in names:
            name = f"{len(names) + 1}-{name}"
        await run_in_threadpool(host.plan_file, upload, name, await file.read())
        names.append(name)
    return names


@router.post("/plans")
async def plan_upload(request: Request):
    """The owner uploads the files of a plan. The board puts them on the agent machine and adds one work item."""
    board = request.app.state.board
    who, f = await board.write_form(request, "operate")
    files, note = plan_form(f)
    upload = time.strftime("%Y%m%d-") + secrets.token_hex(4)
    try:
        names = await put_plan_files(host_of(request), upload, files)
    except (HostError, OSError) as problem:
        raise HTTPException(409, f"The board could not put the files on the machine that runs the agents: {problem}")
    title = str(f.get("title", "")).strip() or (f"Plan: {files[0].filename}" if files else "Plan")
    detail = PLAN_TEXT.format(upload=upload, files="\n".join(f"- {name}" for name in names) or "- no files",
                              note=note or "none")
    try:
        board.ledger.capture(request.state.project, who, str(f.get("key", "")), title[:200], detail=detail,
                             origin=PLAN_ORIGIN + upload)
    except LedgerInvalid as problem:
        raise HTTPException(400, str(problem))
    return RedirectResponse("/plans", 303)
