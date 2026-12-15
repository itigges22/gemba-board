"""The parts of the board that the route files share. create_app (web.py) makes one Board and keeps it in
`app.state.board`; a route reads it from `request.app.state.board`."""
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import secrets
import sqlite3
from typing import Callable

from fastapi import HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from starlette.concurrency import run_in_threadpool

from gemba import jobs
from gemba.accounts.access import Access, valid_csrf
from gemba.agents.autopilot import Autopilot
from gemba.measures.feeds import Scope, read_snapshot
from gemba.measures.upstream import public_id
from gemba.pages import chat_format, settings_overview
from gemba.pages.saved import SAVES, setting_undo
from gemba.vault.operator_receipts import operator_fields
from gemba.work.ledger import (Ledger, LedgerConflict, LedgerInvalid, LedgerNotFound, _identifier, command_authorizer,
                               identity)
from gemba.work.protection import Held
from gemba.work.workflow_v2 import Workflow

# The built React pages: one document and its script and style files. `npm run build` in ui/ makes them, and the
# wheel holds them (docs/decisions/0001-board-pages-in-react.md).
BUNDLE=Path(__file__).with_name("dist")
RECEIPT_HELD="This command is awaiting independent protection. Retry the same request; do not enter it again."
TEMPLATES=Jinja2Templates(directory=str(Path(__file__).with_name("templates")))


def waited(since):
    """How long ago a ledger timestamp was, as the board shows a wait: '3 h 12 min'."""
    minutes=max(0,int((datetime.now(timezone.utc)-datetime.fromisoformat(since)).total_seconds()//60))
    return f"{minutes//60} h {minutes%60} min" if minutes>=60 else f"{minutes} min"


def overdue(due_at):
    """A due time already past, which the board marks Overdue (E-13). Writers store it with Z or +00:00."""
    return bool(due_at) and datetime.fromisoformat(due_at)<datetime.now(timezone.utc)


TEMPLATES.env.filters["waited"]=waited
TEMPLATES.env.tests["overdue"]=overdue
TEMPLATES.env.filters["utc"]=settings_overview.utc
TEMPLATES.env.filters["when"]=settings_overview.when
TEMPLATES.env.filters["public_id"]=public_id
TEMPLATES.env.filters["formatted"]=chat_format.formatted


def protection_status(ledger,project):
    """The agents that work now, and the records that the board saved but the vault has not yet acknowledged."""
    with closing(ledger._connect()) as db:
        db.execute("BEGIN")
        tables={r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        # A table that this board has not made yet holds no rows.
        agents=0
        if "agent_sessions" in tables:
            agents=db.execute("SELECT count(*) FROM agent_sessions WHERE state='working' AND project=?",(project,)).fetchone()[0]
        waiting,oldest=0,None
        if "recovery_events" in tables:
            waiting,oldest=db.execute("SELECT count(*),min(created_at) FROM recovery_events WHERE state='COMMITTED' AND quarantined=0 AND project=?",(project,)).fetchone()
        return {"agents":agents,"waiting":waiting,"oldest":oldest}


async def prepare_receipt(request,protector,who,form):
    """Prepare the operator receipt of this command before it runs. The boundary finishes it after a good answer."""
    try:
        names=operator_fields(request.url.path)
    except Held:
        raise HTTPException(400,"Unknown operator action")
    data={k:str(form[k]) for k in names if k in form}
    if "lizard_csv" in data:
        # A paste can outgrow a receipt; the receipt keeps its digest and the ledger keeps the parsed functions.
        data["lizard_csv"]=hashlib.sha256(data["lizard_csv"].encode()).hexdigest()
    key=_identifier(str(form.get("key","")),"command key")
    receipt=(request.state.project,who,key)
    try:
        await run_in_threadpool(protector.prepare,*receipt,request.url.path,data)
    except (Held,RuntimeError,OSError,LedgerConflict):
        raise HTTPException(503,RECEIPT_HELD)
    request.state.receipt=receipt


@dataclass(frozen=True)
class Board:
    root: Path  # the data folder
    origin: str  # the address that people open, for example https://board.example.test
    primary: str  # the first project of the board; one list of nodes, phones and limits of use holds for all projects
    access: Access
    ledger: Ledger
    workflow: Workflow
    autopilot: Autopilot
    feed_resolver: Callable | None  # feed_resolver(project, source): the Scope of a feed that the project enrolled
    # The cookies of the session and of the remembered browser. A board on plain HTTP (this computer only) cannot
    # use a Secure cookie.
    session_cookie: str
    device_cookie: str
    secure: bool

    def repository_visible(self, project, expected_repo):
        """True for a repository enrolled in the project."""
        if not expected_repo:
            return False
        try:
            return expected_repo in self.workflow.grant(project)["repos"]
        except (LedgerConflict, LedgerNotFound, ValueError, TypeError, sqlite3.Error):
            return False

    def passive_feed(self, project, source):
        """The last reading of a feed that the project may show."""
        # Neither the cache nor the selected project label is permission to
        # disclose a provider. Both grants are re-read for each request.
        scope = self.feed_resolver(project, source) if self.feed_resolver is not None else None
        if not isinstance(scope, Scope) or scope.project != project:
            scope = None
        elif not self.repository_visible(project, scope.repo):
            return dict(read_snapshot(self.root, project, source, scope=None), status="access denied")
        return read_snapshot(self.root, project, source, scope=scope)

    def visible_projects(self, name):
        """The projects that the account can open."""
        # The primary project needs no registration. Other projects require a workflow
        # registration AND a live account grant. The owner makes both with the form "Add a project" (add_project).
        with closing(self.ledger._connect()) as db:
            enrolled={r[0] for r in db.execute("SELECT project FROM wf_projects")} | {self.primary}
        choices=[]
        for p in self.access.readable_projects(name):
            if p in enrolled:
                try: choices.append(identity(p))
                except LedgerInvalid: continue
        return choices

    def actor(self,request,permission):
        """The name of the reader, or a 403 answer. Each route starts with this check."""
        session=request.state.session
        project=request.state.project
        if not session or project is None or not self.access.allows(session["name"],project,permission):
            raise HTTPException(403,"Access denied")
        return session["name"]

    def editable(self,name,project,permission):
        """True when the person may make the change."""
        return bool(name) and self.access.allows(name,project,permission)

    def menu_counts(self,project,user):
        """The badges of the menu: the work that needs triage and the reader's open actions."""
        ledger=self.ledger
        return {"triage":sum(w["state"]=="needs_triage" for w in ledger.list_work(project)),
                "actions":sum(a["state"]=="open" for a in ledger.list_actions(project,user))+len(self.workflow.backup_offers(project,user))}

    def role(self,project,user):
        """The reader's role on the project, or None."""
        if not (user and project): return None
        return next((g["role"] for g in self.access.project_grants(project)[0] if g["name"]==user),None)

    def shell(self,request):
        """What the shell of each page shows: the reader, the project, the menu's counts and the status line.
        board.html reads it for a server page, and GET /api/shell sends it to a React page."""
        access=self.access
        sess=request.state.session or {}
        user=sess.get("name")
        project=request.state.project
        operates=self.editable(user,project,"operate")
        status=protection_status(self.ledger,project) if project else {}
        if user and not operates: status={**status,"agents":None,"waiting":None}
        return {"user":user,"csrf":sess.get("csrf"),"project":project,"projects":request.state.projects,
                # The reader's role on this project, shown under their name in the account menu.
                "role":self.role(project,user),
                # No badge when the reader cannot see the project.
                "status":status,"counts":self.menu_counts(project,user) if self.editable(user,project,"read") else {},
                "autopilot_on":bool(project and self.autopilot.settings(project)["enabled"]),
                "can_operate":operates,
                # Open alerts of the factory itself, for a reader with the "operate" grant; None hides the menu link.
                "alerts":sum(a["closed_at"] is None for a in self.autopilot.alerts()) if operates else None,
                "personal":access.personal_settings(user) if user else None,
                # The same check the Personal settings page makes, so a role it refuses is not shown the link.
                "can_set_personal":self.editable(user,project,"own_action")}

    def page(self,request,title,screen,**values):
        """A page that the server makes from a template."""
        common=self.shell(request)
        user,project=common["user"],common["project"]
        # The receipt's Undo (F-27) on whichever page the save returned to.
        undo=setting_undo(self.ledger,project,user,request.query_params.get("saved","")) if user and project else None
        return TEMPLATES.TemplateResponse(request=request,name="board.html",context={
            "request":request,"origin":self.origin,"title":title,"page":screen,**common,
            "update":common["can_operate"] and jobs.update_waits(self.root),
            # Set by the sidebar's collapse button (board.js); read here so the page arrives already collapsed.
            "rail_collapsed":request.cookies.get("gemba_rail")=="collapsed",
            "saved_message":SAVES.get(request.query_params.get("saved","")),"setting_undo":undo,
            "key":secrets.token_urlsafe(20),**values})

    def react_page(self,request):
        """The document of a page that React draws. The script in it reads the URL and gets the page's data.
        The document names the reader's theme, so the browser paints the empty page in it and a page change
        does not show a white page in dark mode before React draws."""
        theme=self.access.personal_settings(self.actor(request,"read"))["theme"]
        scheme="light dark" if theme=="system" else theme
        page=(BUNDLE/"index.html").read_text()
        return HTMLResponse(page.replace('<meta name="color-scheme" content="light dark">',f'<meta name="color-scheme" content="{scheme}">'))

    async def write_form(self,request,permission):
        """The reader and the form of a recorded change. The command then runs under the checks set here."""
        access,primary=self.access,self.primary
        who=self.actor(request,permission)
        form=await request.form()
        session=access.session(request.cookies.get(self.session_cookie))
        if (not session or session["project"]!=request.state.project
                or not valid_csrf(str(form.get("csrf","")),session["csrf"])):
            raise HTTPException(403,"Form expired")
        protector=request.app.state.operator_receipts
        if protector:
            await prepare_receipt(request,protector,who,form)
        cookie=request.cookies.get(self.session_cookie)
        project=request.state.project
        submitted=str(form.get("csrf",""))
        live=access.session(cookie)
        if (not live or live["name"]!=who or live["project"]!=project or
                not valid_csrf(submitted,live["csrf"]) or project not in self.visible_projects(who) or
                not access.allows(who,project,permission)):
            raise HTTPException(403,"This session no longer authorizes the command")
        @contextmanager
        def guard(target,actor_name):
            if target!=project or actor_name!=who:raise PermissionError("Command scope changed")
            with access.command_guard(cookie,submitted,project,who,permission,primary) as verify_access:
                def verify(db):
                    verify_access(db)
                    if protector is not None:
                        protector.check_authority(db)
                yield verify
        command_authorizer.set(guard)
        return who,form

    def require_in_command(self,check):
        """Run check(db) inside the command's own transaction, after the checks write_form installed."""
        checked=command_authorizer.get()
        @contextmanager
        def guard(target,actor_name):
            with checked(target,actor_name) as verify:
                def both(db):
                    verify(db)
                    check(db)
                yield both
        command_authorizer.set(guard)

    async def password_confirms(self,request,who,password):
        """True when this is the password of the signed-in account. The sign-in limiter counts each wrong password."""
        peer=request.client.host if request.client else "local"
        token=await run_in_threadpool(self.access.login,who,password[:1024],peer)
        if token:
            self.access.logout(token)
        return bool(token)
