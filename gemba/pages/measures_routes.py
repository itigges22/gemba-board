"""The routes of the Measures pages: /measures and its areas "Usage", "Factory flow" and "QA" under /api/measures.

A route gets the shared parts of the board (board.py) from `request.app.state.board`. measure_pages.py,
quality_page.py and factory_measures.py make the answers.
"""
from contextlib import closing
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, HTTPException, Request

from gemba.measures import factory_measures, own_checks, own_scan
from gemba.measures.feeds import scope_status
from gemba.measures.measures import new_findings_chart
from gemba.measures.operator_measures import findings_view, live_ranking, waiting_work
from gemba.pages import measure_pages, page_api, quality_page, work_item
from gemba.pages.work_view import agent_sessions

AREAS=("QA","Factory flow","Usage")
router=APIRouter()


def flow_queue(queue):
    """The work waiting in the queues."""
    return [{**w,"state":work_item.STATE_WORDS[w["state"]]} for w in queue]

@router.get("/measures")
def measures(request:Request,area:str="QA"):
    board=request.app.state.board
    if area not in AREAS: raise HTTPException(404)
    if "project" in request.query_params and request.query_params["project"]!=request.state.project:
        raise HTTPException(403,"Select this project before opening its drilldown")
    return board.react_page(request)  # React draws each area from its route under /api/measures

# ---- Measures, the area "Usage". measure_pages.py makes the answers. ----

def measures_reader(request):
    """The project and the reader of a Measures area."""
    board=request.app.state.board
    project=request.state.project
    if "project" in request.query_params and request.query_params["project"]!=project:
        raise HTTPException(403,"Select this project before opening its drilldown")
    return project,board.actor(request,"read")

@router.get("/api/measures/usage",response_model=page_api.UsageMeasures)
def api_usage(request:Request):
    board=request.app.state.board
    project,who=measures_reader(request)
    today=datetime.now(timezone.utc)
    days=[(today-timedelta(days=13-n)).date().isoformat() for n in range(14)]
    return measure_pages.usage(
        days=days,
        # The autopilot's own Claude, Codex and agy readings, as Departments shows them to the same people.
        plans=board.autopilot.usage() if board.access.allows(who,project,"operate") else None,
        counted=board.autopilot.tokens(days[0]),
        runs=board.autopilot.runs_by_tool(project,(today-timedelta(days=14)).isoformat()),
        titles=board.autopilot.tool_titles())

@router.get("/api/measures/flow",response_model=page_api.Flow)
def api_flow(request:Request):
    """The data of the Measures area "Factory flow"."""
    board=request.app.state.board
    project,_=measures_reader(request)
    rows,now=board.autopilot.factory_rows(project),datetime.now(timezone.utc)
    health_status,health_tone,health=factory_measures.health(rows,now)
    return {
        "health_status":health_status,"health_tone":health_tone,"health":health,
        "numbers":factory_measures.flow_numbers(rows,now),"control":factory_measures.flow_charts(rows,now),
        "in_out":factory_measures.in_out(rows["items"],rows["moves"],now),"stages":factory_measures.stages(rows,now),
        "queue":flow_queue(waiting_work(board.ledger,project,now)),
        "sessions":agent_sessions(board,project),
        "qa_summary":board.autopilot.qa_summary()}

@router.get("/api/measures/quality",response_model=page_api.Quality)
def api_quality(request:Request):
    """The data of the page "Quality" of Measures. The page sends its own query."""
    board=request.app.state.board
    project,query=request.state.project,request.query_params
    if "project" in query and query["project"]!=project:
        raise HTTPException(403,"Select this project before opening its drilldown")
    board.actor(request,"read")
    feeds={name:board.passive_feed(project,name) for name in ("github_checks","sonar")}
    for feed in feeds.values(): feed["scope_status"]=scope_status(feed)
    if not feeds["sonar"]["data"]:
        # A project with no scan service shows the board's own measure of the code (own_scan.py). It has the
        # cyclomatic complexity only.
        with closing(board.ledger._connect()) as db:
            feeds["sonar"]["data"]=own_scan.latest(db,project)
        query={**query,"metric":"cyclomatic"}
    if not feeds["github_checks"]["data"]:
        # A project with no feed of the checks shows the board's own reading of them (own_checks.py).
        with closing(board.ledger._connect()) as db:
            feeds["github_checks"]["data"]=own_checks.latest(db,project)
    checks,sonar=feeds["github_checks"]["data"],feeds["sonar"]["data"]
    findings=findings_view(sonar) if sonar else None
    # The page shows each file of the folder and cuts the list itself, so the ranking has no pages.
    ranking=live_ranking(project,{**query,"show":"all"},sonar) if sonar else None
    status,tone,tiles=quality_page.top(checks,sonar)
    rows,now=board.autopilot.factory_rows(project),datetime.now(timezone.utc)
    return {
        "status":status,"tone":tone,"warnings":quality_page.warnings(feeds),"tiles":tiles,
        "numbers":factory_measures.quality_numbers(rows,now),
        "process":factory_measures.quality_charts(rows,now),
        "charts":quality_page.charts(sonar,sonar and new_findings_chart(sonar["new_findings"])),
        "hardest":quality_page.hardest_files(sonar),
        "families":[{"name":r["name"],"value":r["value"],"share":r["share"]} for r in findings["rows"]] if findings else [],
        "records":quality_page.records(feeds,findings),
        "files":ranking and quality_page.files(ranking)}
