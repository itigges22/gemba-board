"""The routes of the Settings page: /operations, /api/operations and each form under /operations.

A route gets the shared parts of the board (board.py) from `request.app.state.board`. operations_page.py makes the
parts of the page, and this file reads the records and applies each form.
"""
from contextlib import closing
import re
import time

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool

from gemba.accounts.access import password_hash, valid_csrf
from gemba.agents import model_choice, nodes, usage_limit
from gemba.agents import settings as limits
from gemba.agents.autopilot import DEPARTMENTS, HostError, agent_host
from gemba.measures import sonar_key
from gemba.notices import notice_escalation
from gemba.notices import notices as notice_sender
from gemba.pages import operations_page, page_api, settings_overview, work_item
from gemba.pages.saved import SAVES, redirect_saved, setting_undo
from gemba.work import escalation
from gemba.work.ledger import LedgerConflict, LedgerInvalid

MAX_SLOTS=1000
router=APIRouter()


@router.get("/operations")
def ops(request:Request):
    board=request.app.state.board
    return board.react_page(request)

@router.get("/settings")
def settings_address(request:Request):
    """The Settings page has the address /operations: the links of other pages and each save go there."""
    return RedirectResponse("/operations",303)

def phone_rows(board):
    """The phone of each account that gets notices, without its token."""
    with closing(board.ledger._connect()) as db, db:
        return [[name,p["server"],p["topic"]] for name,p in notice_sender.ntfy_accounts(db)[0].items()]

def settings_parts(board,project,who,projects):
    """The parts of the Settings page in the order of the page: each group, and in a group the part that the
    reader uses most. operations_page.py makes each part and gives a form only to a reader who may use it."""
    roles=[{"role":d["role"],"slots":d["slots"]} for d in board.workflow.floor(project)]
    with closing(board.ledger._connect()) as db:
        limit={"ceiling":usage_limit.usage_ceiling(db),"warning":usage_limit.usage_warning(db)}
        node_rows=nodes.nodes(db)
        limit_values=limits.all_values(db,project)
    grants,changes=board.access.project_grants(project)
    can_operate,can_tune=board.editable(who,project,"operate"),board.editable(who,project,"tune")
    settings=settings_overview.overview(board.ledger,project,board.primary,roles,limit,board.workflow.roster(project),
                                        grants,changes,who,can_operate)
    delegated=[r["role"] for r in roles if board.access.delegated(who,project,r["role"])] if can_tune else []
    # Some settings are for the whole board. Their forms are on the first project only.
    whole_board=project==board.primary and can_operate
    return [
        operations_page.usage_limit(settings["workspace"],limit,whole_board),
        operations_page.limits(limit_values,limits.KEYS,can_operate),
        operations_page.notices(settings["notices"],can_tune),
        operations_page.exception_escalation(settings["escalation"],who,can_operate),
        operations_page.access(settings["access"],board.access.active_roles(),
                               board.access.unassigned_actions() if can_operate else [],can_operate),
        operations_page.departments(settings["departments"],delegated,can_operate),
        operations_page.models(board.autopilot.models(),board.autopilot.tool_titles(),can_operate),
        operations_page.model_key(bool(board.autopilot.models()["settings"]["key"]),can_operate),
        operations_page.keys(sonar_key.state(settings_overview.recorded(board.ledger,project,[sonar_key.COMMAND])),
                             board.autopilot.target(project)[0],can_operate),
        operations_page.phones(phone_rows(board) if can_operate else [],whole_board),
        operations_page.display(),
        operations_page.nodes(node_rows,nodes.authorized_line(board.root) if can_operate else "",whole_board),
        operations_page.projects([[p,board.autopilot.target(p)[0]] for p in projects],board.primary,whole_board),
    ]

@router.get("/api/operations",response_model=page_api.Operations)
def api_operations(request:Request):
    """What the Settings page shows."""
    board=request.app.state.board
    project=request.state.project
    who=board.actor(request,"read")
    auto=board.autopilot.settings(project)
    saved=request.query_params.get("saved","")
    undo=setting_undo(board.ledger,project,who,saved)
    return {
        "csrf":request.state.session["csrf"],"saved":SAVES.get(saved),
        "undo":undo and work_item.form("Undo",undo["route"],[work_item.hidden(k,v) for k,v in undo["fields"].items()],
                                       button=f"Undo · back to {undo['before']}"),
        "autopilot_on":bool(auto["enabled"]),"agents_limit":auto["max_sessions"],
        "agents_working":sum(s["state"]=="working" for s in board.autopilot.sessions(project)),
        "repository":board.autopilot.target(project)[0],"work_branch":auto["branch"],
        "autopilot_forms":operations_page.autopilot_forms(auto) if board.editable(who,project,"operate") else [],
        "parts":settings_parts(board,project,who,request.state.projects)}

def confirm_step(message,button):
    """The answer to a high-impact form that arrives without its confirmation. The page shows the message and a
    button with this label; the button sends the form again with confirm=yes."""
    return JSONResponse({"detail":message,"confirm":button},428)

async def unconfirmed(request,permission):
    """True when a high-impact form arrives without its confirmation. The route then shows the confirmation step
    before write_form, so the step prepares no receipt and changes nothing."""
    board=request.app.state.board
    who=board.actor(request,permission)
    form=await request.form()
    return board.editable(who,request.state.project,permission) and form.get("confirm")!="yes"

# Access changes live in access.sqlite with their own history, so like a personal setting they record no ledger
# command and need no work-mode receipt. The owner confirms each one with their password.
async def access_form(request):
    """The project owner and their access form, after the same checks as every other board write."""
    board=request.app.state.board
    who=board.actor(request,"operate")
    form=await request.form()
    session=request.state.session
    if session["project"]!=request.state.project or not valid_csrf(str(form.get("csrf","")),session["csrf"]):
        raise HTTPException(403,"Form expired")
    return who,form

async def owner_unconfirmed(request,who,form):
    """Why the owner's reason and password do not confirm the change, or an empty string when they do."""
    board=request.app.state.board
    if not str(form.get("reason","")).strip():
        return "Give a reason for the access change."
    if not await board.password_confirms(request,who,str(form.get("owner_password",""))):
        return "Your password did not confirm the change. Enter it again, or retry later."
    return ""

@router.post("/operations/access/grant")
async def grant_access(request:Request):
    """The owner grants an account a role here, or changes it. A password invites a new account."""
    board=request.app.state.board
    project=request.state.project
    who,form=await access_form(request)
    name,role=str(form.get("name","")).strip(),str(form.get("role",""))
    days,password=str(form.get("days","")).strip(),str(form.get("password",""))
    if not 1<=len(name)<=128:
        problem="Enter an account name of 1 to 128 characters."
    elif days and not (days.isdigit() and 1<=int(days)<=3650):
        problem="Enter the days until the grant expires, 1 to 3650. Only an owner grant may have no expiry."
    elif password and len(password)<12:
        problem="Use at least 12 characters for the new account's password."
    else:
        problem=await owner_unconfirmed(request,who,form)
    if problem:
        raise HTTPException(400,problem)
    until_s=int(time.time())+int(days)*86400 if days else None
    try:
        board.access.enroll(name,password_hash(password) if password else None,project,role,until_s,
                      str(form["reason"]).strip(),actor=who)
    except ValueError as refused:
        raise HTTPException(400,str(refused))
    return redirect_saved("/operations#settings-access","grant")

@router.post("/operations/access/password")
async def reset_access_password(request:Request):
    """The owner sets a new password for an account of this project. The account's sessions and passkeys end."""
    board=request.app.state.board
    who,form=await access_form(request)
    name,password=str(form.get("name","")),str(form.get("password",""))
    problem=await owner_unconfirmed(request,who,form)
    if not problem and name not in {g["name"] for g in board.access.project_grants(request.state.project)[0]}:
        problem="No account of this project has this name."
    if not problem and not 12<=len(password)<=1024:
        problem="Use a password of 12 characters or more."
    if problem:
        raise HTTPException(400,problem)
    board.access.reset_password(name,password_hash(password))
    return redirect_saved("/operations#settings-access","password-reset")

@router.post("/operations/access/role")
async def change_role(request:Request):
    """The owner changes the actions of one role. The change applies to each project of the board."""
    board=request.app.state.board
    who,form=await access_form(request)
    problem=await owner_unconfirmed(request,who,form)
    if problem:
        raise HTTPException(400,problem)
    roles=board.access.active_roles()
    role=str(form.get("role",""))
    if role not in roles:
        raise HTTPException(400,"Select a role.")
    actions=[a.strip() for a in str(form.get("actions","")).split(",") if a.strip()]
    try:
        board.access.change_policy(roles|{role:actions},board.access.active_policy_version(),who,str(form["reason"]).strip(),"active")
    except ValueError as refused:
        raise HTTPException(400,str(refused))
    return redirect_saved("/operations#settings-access","role")

@router.post("/operations/access/revoke")
async def revoke_access(request:Request):
    board=request.app.state.board
    project=request.state.project
    who,form=await access_form(request)
    name=str(form.get("name",""))
    problem=await owner_unconfirmed(request,who,form)
    if problem:
        raise HTTPException(400,problem)
    try:
        board.access.revoke(name,project,str(form["reason"]).strip(),actor=who)
    except ValueError as refused:
        raise HTTPException(400,str(refused))
    return redirect_saved("/operations#settings-access","revoke")

@router.post("/operations/project")
async def add_project(request:Request):
    """The owner connects one more repository to the factory as a new project, and becomes its owner. The
    owner's password confirms it. The ledger records the command in the new project."""
    board=request.app.state.board
    who=board.actor(request,"operate")
    form=await request.form()
    session=request.state.session
    if session["project"]!=request.state.project or not valid_csrf(str(form.get("csrf","")),session["csrf"]):
        raise HTTPException(403,"Form expired")
    if request.state.project!=board.primary or not board.editable(who,board.primary,"operate"):
        raise HTTPException(403,f"Only the owner adds a project, from the {board.primary} project")
    name,repository=str(form.get("name","")).strip(),str(form.get("repository","")).strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,39}",name):
        raise HTTPException(400,"Give the project a name of 1 to 40 letters, digits, hyphens, dots or underscores.")
    # The same form that the agent host accepts (gemba/agents/agent_host/gemba-session).
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*/[A-Za-z0-9_][A-Za-z0-9_.-]*",repository) or len(repository)>140:
        raise HTTPException(400,"Give the repository as GitHub names it, for example example/project.")
    if not await board.password_confirms(request,who,str(form.get("owner_password",""))):
        raise HTTPException(400,"Your password did not confirm the change. Enter it again, or retry later.")
    try: registered=board.workflow.grant(name)["repos"]
    except LedgerConflict: registered=None  # no project has this name
    if registered not in (None,[repository]):
        raise HTTPException(409,f"A project with the name {name} exists. Choose another name.")
    # The same key makes a second send of the same form safe: the ledger answers it with the first result.
    board.workflow.register_project(name,who,"add-project",revision=1,steward=who,repos=[repository],hosts=[])
    board.access.enroll(who,None,name,"owner",reason="Added the project on the board",actor=who)
    return redirect_saved("/operations#settings-projects","project")

# ---- Nodes: the machines that run the agent sessions (nodes.py). One list holds for all projects. ----

async def node_form(request):
    """The owner and the form of a change to the nodes or the phones. One list of each holds for all projects,
    so they are set from the primary project."""
    board=request.app.state.board
    who,f=await board.write_form(request,"operate")
    if request.state.project!=board.primary:
        raise HTTPException(403,f"Set this from the {board.primary} project")
    return who,f

@router.post("/operations/nodes/add")
async def add_node(request:Request):
    board=request.app.state.board
    who,f=await node_form(request)
    try: port=int(str(f.get("port","22")))
    except ValueError: raise HTTPException(400,"The SSH port is a number from 1 to 65535.")
    try:
        nodes.add_node(board.ledger,board.primary,who,str(f.get("key","")),str(f.get("name","")).strip(),
                       str(f.get("target","")).strip(),["agents"],port)
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-nodes","node")

@router.post("/operations/nodes/remove")
async def remove_node(request:Request):
    board=request.app.state.board
    who,f=await node_form(request)
    try: nodes.remove_node(board.ledger,board.primary,who,str(f.get("key","")),str(f.get("name","")))
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-nodes","node-removed")

@router.post("/operations/nodes/test")
async def test_node(request:Request):
    """Ask the node's session script for its list of sessions. The first test accepts the node's host key."""
    board=request.app.state.board
    _,f=await node_form(request)
    with closing(board.ledger._connect()) as db:
        node=next((n for n in nodes.nodes(db) if n["name"]==str(f.get("name",""))),None)
    if node is None: raise HTTPException(400,"No node has this name.")
    try: await run_in_threadpool(request.app.state.node_host(nodes.ssh_command(board.root,node,first_contact=True)).list)
    except (OSError,HostError) as exc:
        raise HTTPException(409,f"The board could not reach the node: {exc}")
    return redirect_saved("/operations#settings-nodes","node-tested")

@router.post("/operations/notices/set")
async def set_phone(request:Request):
    board=request.app.state.board
    who,f=await node_form(request)
    try:
        notice_sender.set_phone(board.ledger,board.primary,who,str(f.get("key","")),*(str(f.get(name,"")).strip()
                                for name in ("account","server","topic","token")))
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-phones","phone")

@router.post("/operations/notices/remove")
async def remove_phone(request:Request):
    board=request.app.state.board
    who,f=await node_form(request)
    try: notice_sender.remove_phone(board.ledger,board.primary,who,str(f.get("key","")),str(f.get("account","")))
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-phones","phone-removed")

@router.post("/operations/usage-ceiling")
async def usage_ceiling(request:Request):
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"operate")
    # One ceiling covers every project, so it is set from the primary project.
    if project!=board.primary:
        raise HTTPException(403,f"Set the usage ceiling from the {board.primary} project")
    try: percent,warning=int(str(f.get("percent",""))),int(str(f.get("warning","")))
    except ValueError: raise HTTPException(400,"Enter whole percents from 1 to 100.")
    try: usage_limit.set_usage_ceiling(board.ledger,project,who,str(f.get("key","")),percent,warning)
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-workspace","usage-ceiling")

@router.post("/operations/limits")
async def save_limits(request:Request):
    """The owner changes the limits of the autopilot for this project (settings.py)."""
    board=request.app.state.board
    who,f=await board.write_form(request,"operate")
    try: values={key:int(str(f.get(key,""))) for key in limits.DEFAULTS}
    except ValueError: raise HTTPException(400,"Give a whole number for each limit.")
    try: limits.set_values(board.ledger,request.state.project,who,str(f.get("key","")),values)
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-limits","limits")

@router.post("/operations/escalation")
async def escalation_route(request:Request):
    """PRD 101: department exceptions go through Planning unless an owner has them come to them directly."""
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"operate")
    escalation.record(board.ledger,project,who,str(f.get("key","")),direct=f.get("route")=="direct")
    return redirect_saved("/operations#settings-escalation","escalation")

@router.post("/operations/autopilot")
async def autopilot_settings(request:Request):
    """The owner turns autopilot on or off, sets how many agent sessions may work at once, sets the work
    branch of the project's repository, and writes the plan that the Factory floor shows."""
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"operate")
    try: count=int(str(f.get("max_sessions","")))
    except ValueError: raise HTTPException(400,"Enter a whole number of sessions.")
    on=f.get("enabled")=="on"
    if on and not board.autopilot.target(project)[0]:
        raise HTTPException(400,"This project has no repository, so the agents have no place to build. "
                                "Give the project a repository first.")
    plan=str(f["plan"]).strip() if "plan" in f else None  # a form with no plan field keeps the plan
    try: board.autopilot.save_settings(project,who,str(f.get("key","")),on,count,str(f.get("branch","")).strip() or None,plan)
    except ValueError as exc: raise HTTPException(400,str(exc))
    if on:
        # A repository with no automatic check gets one work item for them, unless the owner set that off.
        host=request.app.state.factory_host or agent_host(board.ledger,board.root)
        await run_in_threadpool(board.autopilot.add_ci_item,project,who,f"{f.get('key','')}/ci-item",host)
    return redirect_saved("/operations#autopilot","autopilot")

@router.post("/operations/models/key")
async def model_key(request:Request):
    """The owner saves the key of Artificial Analysis for this installation, or removes it with an empty field.
    The field is `api_key`, because `key` is the command key of each form."""
    board=request.app.state.board
    who,f=await board.write_form(request,"operate")
    try: board.autopilot.save_model_key(request.state.project,who,str(f.get("key","")),str(f.get("api_key","")).strip())
    except ValueError as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#keys-models","model-key")

@router.post("/operations/keys/sonar")
async def sonar_key_replace(request:Request):
    """The owner enters a new key of SonarQube Cloud. The board checks it and sends it to GitHub through the agent
    container (sonar_key.py); it keeps no copy. The field is `new_key`, because `key` is the command key."""
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"operate")
    repository,new_key,expires=board.autopilot.target(project)[0],str(f.get("new_key","")).strip(),str(f.get("expires","")).strip()
    try: await run_in_threadpool(sonar_key.check,repository,new_key,expires)
    except ValueError as exc: raise HTTPException(400,str(exc))
    try:
        host=request.app.state.factory_host or agent_host(board.ledger,board.root)
        await run_in_threadpool(sonar_key.send,board.ledger,project,who,str(f.get("key","")),repository,host,new_key,expires)
    except (OSError,HostError) as exc:
        raise HTTPException(502,f"The board could not send the key to GitHub: {exc}")
    return redirect_saved("/operations#keys","sonar-key")

@router.post("/operations/models/own")
async def model_own(request:Request):
    """The owner chooses the tool and the model of each kind of work by hand, or gives the choice back to the board."""
    board=request.app.state.board
    who,f=await board.write_form(request,"operate")
    try: board.autopilot.save_own_models(request.state.project,who,str(f.get("key","")),{kind:str(f.get(f"own_{kind}","")) for kind in model_choice.KINDS})
    except ValueError as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-models","model-own")

@router.post("/operations/models/scores")
async def model_scores(request:Request):
    """The owner sets the two lines of each kind of work: its lowest score, in percent of the best score, and its
    highest cost."""
    board=request.app.state.board
    who,f=await board.write_form(request,"operate")
    try:
        lowest={kind:int(str(f.get(kind,""))) for kind in model_choice.KINDS}
        highest_cost={kind:int(str(f.get(f"{kind}_cost",""))) for kind in model_choice.KINDS}
        board.autopilot.save_model_scores(request.state.project,who,str(f.get("key","")),lowest,highest_cost)
    except ValueError: raise HTTPException(400,"Give each lowest score as a whole number from 1 to 100, and each highest cost as a whole number from 1 to 1000000.")
    return redirect_saved("/operations#settings-models","model-scores")

@router.post("/operations/notices")
async def notice_escalation_settings(request:Request):
    """F-52: the project maintainer sets the backup ping and the acknowledgement deadline."""
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"tune")
    if f.get("backup") not in ("on","off"): raise HTTPException(400,"Choose whether a backup owner is pinged.")
    text=str(f.get("ack_minutes","")).strip()
    try: ack_minutes=int(text) if text else None
    except ValueError: raise HTTPException(400,"Enter a whole number, or leave the field blank.")
    try: notice_escalation.record(board.ledger,project,who,str(f.get("key","")),backup=f["backup"]=="on",
                                  ack_minutes=ack_minutes)
    except LedgerInvalid as exc: raise HTTPException(400,str(exc))
    return redirect_saved("/operations#settings-notices","notices")

@router.post("/operations/department")
async def department_capacity(request:Request):
    """The owner sets the size of a department with the plus and minus buttons of the Departments page. The
    factory does not pause for it: each start of an agent run reads the size, so the new size applies to the
    next start and changes no run that works now."""
    board=request.app.state.board
    project=request.state.project
    who,f=await board.write_form(request,"tune")
    role=str(f.get("role",""))
    if role not in DEPARTMENTS.values(): raise HTTPException(400,"Choose a department of the factory.")
    try: size=int(str(f.get("slots","")))
    except ValueError: raise HTTPException(400,"Enter a whole number.")
    if not 0<=size<=MAX_SLOTS: raise HTTPException(400,f"Choose a size from 0 to {MAX_SLOTS}.")
    board.autopilot.set_size(project,who,str(f.get("key","")),role,size)
    # The page sends this form with fetch and shows the new size in place, so the answer is not a redirect.
    return {"role":role,"size":size}

@router.post("/operations/drain")
async def drain(request:Request):
    """The owner drains any agent. A maintainer drains only in a department the owner delegated to them."""
    board=request.app.state.board
    project=request.state.project
    who=board.actor(request,"tune")
    owner=board.access.allows(who,project,"operate")
    permission="operate" if owner else "tune"
    if await unconfirmed(request,permission):
        return confirm_step("The agent takes no new work. Work it holds finishes first. This page cannot enroll it "
                            "again.","Take the agent out of service")
    who,f=await board.write_form(request,permission)
    agent=str(f.get("agent",""))
    if not owner:
        def delegated(db):
            row=db.execute("SELECT role FROM wf_agents WHERE project=? AND agent=?",(project,agent)).fetchone()
            # Read under the access lock the command guard holds, so a withdrawn delegation cannot slip past.
            if not row or not board.access.delegated(who,project,row["role"]):
                raise LedgerConflict("No department delegation covers this agent")
        board.require_in_command(delegated)
    board.workflow.drain_agent(project,who,str(f.get("key","")),agent)
    return redirect_saved("/operations#settings-departments","drain")
