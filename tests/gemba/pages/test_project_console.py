"""One board with two synthetic project scopes; no external service or real recovery data."""
import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime
from zoneinfo import ZoneInfo
from contextlib import closing

import pytest
from starlette.testclient import TestClient

from gemba.accounts.access import Access, password_hash
from gemba.work.ledger import PLAN_FIELDS, LedgerConflict
from gemba.pages.web import COOKIE, create_app

ORIGIN="https://board.example.test"
HEADERS={"origin":ORIGIN}
PASSWORD="synthetic login for console tests"

def receipt(path, obj):
    path.write_text(json.dumps(obj))
    return hashlib.sha256(path.read_bytes()).hexdigest()

@pytest.fixture
def board(tmp_path):
    feed_registry={}
    app=create_app(root=tmp_path/"state",project="Demo",origin=ORIGIN,
        feed_resolver=lambda project, source: feed_registry.get((project, source)))
    app.state.test_feed_registry=feed_registry
    wf=app.state.workflow
    wf.register_project("Demo","principal","reg-primary",revision=1,steward="owner",repos=["example/project"],hosts=[])
    wf.register_project("FRESH","principal","reg-1",revision=1,steward="owner",repos=["test/other"],hosts=[])
    stored=password_hash(PASSWORD); access=app.state.access; until=int(time.time())+600
    for project in ("Demo","FRESH","GRANT_ONLY"):
        access.enroll("owner",stored,project,"owner")
    access.enroll("reviewer",stored,"FRESH","viewer",until)
    access.enroll("second-viewer",stored,"Demo","viewer",until)
    access.enroll("unenrolled",stored,"GRANT_ONLY","owner")
    for p in ("Demo","FRESH"):
        app.state.ledger.capture(p,"owner","same-key",p+" private work",kind="todo")
    return app

def login(board, name):
    client=TestClient(board,base_url=ORIGIN)
    response=client.post("/login",data={"name":name,"password":PASSWORD},headers=HEADERS)
    assert response.status_code==200
    return client

def csrf(board,client):
    return board.state.access.session(client.cookies[COOKIE])["csrf"]

def post(client,url,**fields):
    return client.post(url,data=fields,headers=HEADERS,follow_redirects=False)

def test_one_board_rotating_scope_and_cross_scope_write(board):
    client=login(board,"owner")
    home=client.get("/work/999999").text  # the server makes the error page of a missing item
    assert '<form class="project"' in home and "GRANT_ONLY" not in home  # the control that switches the project
    assert client.get("/api/shell").json()["projects"]==["Demo","FRESH"]
    assert [w["title"] for w in client.get("/api/floor").json()["work"]]==["Demo private work"]
    a=board.state.ledger.list_work("Demo")[0]
    first=csrf(board,client)
    assert post(client,"/project",csrf="ñ",project="FRESH").status_code==403
    assert post(client,"/project",csrf=first,project="GRANT_ONLY").status_code==403
    assert post(client,"/project",csrf=first,project="FRESH").status_code==303
    second=csrf(board,client)
    assert second!=first
    assert [w["title"] for w in client.get("/api/floor").json()["work"]]==["FRESH private work"]
    for area in ("QA","Usage","Factory flow"):
        assert client.get("/measures",params={"area":area}).status_code==200
    assert client.get("/measures?project=Demo").status_code==403
    assert client.get("/api/measures/quality?project=Demo").status_code==403
    assert client.get(f"/work/{a['id']}").status_code==404
    assert post(client,f"/work/{a['id']}/personal",csrf=second,key="try-other",version=a["version"],title="changed").status_code==404
    fields=dict(key="stale-add",title="accident",kind="todo")
    assert post(client,"/work",csrf=first,**fields).status_code==403
    assert post(client,"/project",csrf=first,project="Demo").status_code==403
    assert post(client,"/work",csrf=second,key="new",title="Fresh item",kind="todo").status_code==303
    assert post(client,"/project",csrf=second,project="Demo").status_code==303
    assert csrf(board,client) not in (first,second)
    assert post(client,"/work",csrf=first,**fields).status_code==403
    assert not any(r["title"]=="accident" for p in ("Demo","FRESH") for r in board.state.ledger.list_work(p))
    assert board.state.ledger.get_work("Demo",a["id"])["title"]=="Demo private work"

def test_viewer_access_is_enrolled_read_only_and_rechecked(board):
    client=login(board,"reviewer")
    floor=client.get("/api/floor").text
    assert "FRESH private work" in floor and "Demo" not in floor
    assert '<form class="project"' not in client.get("/work/999999").text and client.get("/api/shell").json()["projects"]==["FRESH"]
    token=csrf(board,client)
    assert post(client,"/project",csrf=token,project="Demo").status_code==403
    assert post(client,"/work",csrf=token,key="x",kind="todo",title="not allowed").status_code==403
    for area in ("QA","Usage","Factory flow"):
        assert client.get("/measures",params={"area":area}).status_code==200
    board.state.access.revoke("reviewer","FRESH")
    assert client.get("/",follow_redirects=False).headers["location"]=="/login"
    unauthorized=TestClient(board,base_url=ORIGIN)
    assert post(unauthorized,"/login",name="unenrolled",password=PASSWORD).status_code==401

def test_unregistration_never_rebinds_an_open_form(board):
    client=login(board,"owner")
    assert post(client,"/project",csrf=csrf(board,client),project="FRESH").status_code==303
    existing=csrf(board,client)
    with closing(board.state.ledger._connect()) as db,db:
        db.execute("DELETE FROM wf_projects WHERE project='FRESH'")
    assert client.get("/").status_code==403
    assert post(client,"/work",csrf=existing,key="stale",kind="todo",title="secret").status_code==403
    assert len(board.state.ledger.list_work("Demo"))==1

def test_legacy_session_schema_migrates_without_preserving_old_form_authority(tmp_path):
    path=tmp_path/"access.sqlite"
    with closing(sqlite3.connect(path)) as db,db:
        db.execute("CREATE TABLE sessions(token_hash TEXT PRIMARY KEY,name TEXT NOT NULL,csrf TEXT NOT NULL,until_s INTEGER NOT NULL)")
    access=Access(path)
    access.enroll("owner",password_hash(PASSWORD),"Demo","owner")
    token=access.login("owner",PASSWORD)
    initial=access.session(token)
    assert initial["project"] is None
    assert access.select_project(token,initial["csrf"],None,"Demo")
    assert access.session(token)["csrf"]!=initial["csrf"]
    assert not access.select_project(token,initial["csrf"],None,"Demo")

def test_external_protection_is_required_before_creation_and_acknowledgement(board):
    from gemba.work.protection import Held
    class Protector:
        def check_authority(self,db=None):pass
        def __init__(self): self.prepared=[]; self.finished=[]; self.fail=None
        def prepare(self,*args):
            self.prepared.append(args)
            if self.fail=="prepare": raise Held("offline")
        def finish(self,project,actor,key):
            self.finished.append((project,actor,key))
            if self.fail=="finish": raise Held("unconfirmed")
    receipt=Protector();board.state.operator_receipts=receipt
    owner=login(board,"owner")
    payload=dict(kind="todo",title="protected todo",detail="recover this work",key="receipt-test",csrf=csrf(board,owner),
                 password="never keep arbitrary fields")
    receipt.fail="prepare"
    assert post(owner,"/work",**payload).status_code==503
    assert not any(r["title"]=="protected todo" for r in board.state.ledger.list_work("Demo"))
    assert receipt.prepared[-1]==("Demo","owner","receipt-test","/work",
                                 {"kind":"todo","title":"protected todo","detail":"recover this work"})
    receipt.fail="finish"
    result=post(owner,"/work",**payload)
    assert result.status_code==503 and "Retry the same request" in result.text and "location" not in result.headers
    receipt.fail=None
    assert post(owner,"/work",**payload).status_code==303
    assert receipt.finished==[("Demo","owner","receipt-test")]*2
    assert len([r for r in board.state.ledger.list_work("Demo") if r["title"]=="protected todo"])==1
    reviewer=login(board,"reviewer")
    assert post(reviewer,"/work",**(payload|{"csrf":csrf(board,reviewer)})).status_code==403
    assert len(receipt.prepared)==3

def test_project_reviewers_see_project_attributed_passive_feeds(board,tmp_path,monkeypatch):
    from dataclasses import replace
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    valid=Scope("FRESH","test/other","dev",1,"FRESH-sonar-marker","connector1")
    def put(scope, marker):
        for source,data in (
                ("github_ready",dict(repo=scope.repo,target=scope.target,scoped_issue_count=3,
                                    items=[dict(number=2,title=marker+"-intake-marker")])),
                ("github_checks",dict(repo=scope.repo,target=scope.target,head="a"*40,
                                      runs=[dict(name=marker+"-checks-marker",status="completed",conclusion="failure")])),
                ("sonar",dict(component=scope.sonar,branch=scope.target,metrics=dict(coverage=42),unavailable_metrics=[]))):
            generation,_=cache.begin(scope,source); assert cache.finish(scope,source,generation,data)
    put(valid,"FRESH")
    wrong=replace(valid,repo="test/FRESH",sonar="Foreign-sonar-canary")
    put(wrong,"Foreign")
    viewer=login(board,"reviewer")
    def texts():
        return viewer.get("/api/measures/quality").text+viewer.get("/api/work?view=triage").text
    def warnings():
        return viewer.get("/api/measures/quality").json()["warnings"]
    # Both registrations are required. A valid project role and a matching
    # project label in cache alone authorize no feed reads.
    assert "FRESH-checks-marker" not in texts() and "Foreign-checks-marker" not in texts()
    for s in ("github_checks","github_ready","sonar"):
        board.state.test_feed_registry[("FRESH",s)] = wrong
    assert "Foreign-checks-marker" not in texts() and "Foreign-sonar-canary" not in texts()
    # C-29: a scope registered to a repository outside the project's grant reads Access denied, not unavailable.
    assert "You do not have access to the data of the code scan." in warnings()
    for s in ("github_checks","github_ready","sonar"):
        board.state.test_feed_registry[("FRESH",s)] = valid
    observed=texts()
    assert all(m in observed for m in ("FRESH-checks-marker","FRESH-sonar-marker","FRESH-intake-marker"))
    # The two feeds are current and open to this reader, so the page has no warning.
    assert warnings()==[]
    assert "Foreign-" not in observed
    del board.state.test_feed_registry[("FRESH","sonar")]
    assert "FRESH-sonar-marker" not in texts() and "FRESH-checks-marker" in texts()
    board.state.test_feed_registry[("FRESH","github_checks")] = replace(valid,target="release")
    assert "FRESH-checks-marker" not in texts()
    gen,_=cache.begin(valid,"github_ready")
    assert not cache.finish(valid,"github_ready",gen,error="source read incomplete")
    assert "FRESH-intake-marker" in texts()
    # The floor names a feed past its freshness window and the reason it failed (U-11).
    stale=[a for a in viewer.get("/api/floor").json()["attention"] if a["text"].startswith("GitHub Ready issues")]
    assert [a["mark"] for a in stale]==["Old data"]
    assert " · last good reading " in stale[0]["text"] and stale[0]["text"].endswith(" · source read incomplete")
    board.state.workflow.register_project("FRESH","principal","revoke-source-repo",revision=2,steward="owner",
                                          repos=["test/new"],hosts=[])
    assert "FRESH-intake-marker" not in texts()

def test_live_complexity_ranking_reads_stale_after_a_failed_sonar_refresh(board,tmp_path,monkeypatch):
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    scope=Scope("FRESH","test/other","dev",1,"FRESH-sonar","connector1")
    board.state.test_feed_registry[("FRESH","sonar")]=scope
    scan=dict(component=scope.sonar,branch=scope.target,analysis_at="2026-11-05T12:00:00+00:00",analysis_id="scan-1",
              revision="b"*40,metrics=dict(complexity=7),unavailable_metrics=[],
              files=[dict(path="a.py",cyclomatic=7,cognitive=None)])
    generation,_=cache.begin(scope,"sonar")
    assert cache.finish(scope,"sonar",generation,scan)
    viewer=login(board,"reviewer")
    def quality():
        return viewer.get("/api/measures/quality",params={"metric":"cyclomatic"}).json()

    assert quality()["warnings"]==[]

    generation,_=cache.begin(scope,"sonar")
    assert not cache.finish(scope,"sonar",generation,error="Sonar read incomplete")

    # The last good scan stays on the page, and the page says that its data is old.
    stale=quality()
    assert stale["warnings"]==["The data of the code scan is old: the newest reading failed."]
    assert [(row["name"],row["value"]) for row in stale["files"]["rows"]]==[("a.py",7)]

def test_quality_opens_with_a_status_and_tiles_and_an_unknown_value_is_never_zero(board,tmp_path,monkeypatch):
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    scope=Scope("FRESH","test/other","dev",1,"FRESH-sonar","connector1")
    board.state.test_feed_registry[("FRESH","sonar")]=scope
    scan=dict(component=scope.sonar,branch=scope.target,analysis_at="2026-11-05T12:00:00+00:00",analysis_id="scan-1",
              revision="b"*40,metrics=dict(complexity=7),unavailable_metrics=[],files=[],
              findings=[dict(id="AY-1",rule="python:S1192",severity="MAJOR",status="OPEN",first_seen="2026-11-01T08:00:00+00:00")])
    generation,_=cache.begin(scope,"sonar")
    assert cache.finish(scope,"sonar",generation,scan)
    viewer=login(board,"reviewer")

    quality=viewer.get("/api/measures/quality").json()

    # The scan gives no pass state and the board read no check, so the page does not say that quality is good.
    assert (quality["status"],quality["tone"])==("No fault found, but the automatic checks have no result yet.","neutral")
    # A tile shows only for a number that this board has a source for.
    assert [(tile["label"],tile["value"]) for tile in quality["tiles"]]==[
        ("Automatic checks that pass","Unknown"),("Open security alerts","Unknown")]
    # The detail is the scan only.
    assert [record["title"] for record in quality["records"]]==["Code scan: all measures"]

def test_a_shared_ranking_url_restores_its_metric_folder_and_search(board,tmp_path,monkeypatch):
    # F-25: every filter state is a GET URL, so opening it again (or Back) shows the same view.
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    scope=Scope("FRESH","test/other","dev",1,"FRESH-sonar","connector1")
    board.state.test_feed_registry[("FRESH","sonar")]=scope
    files=[dict(path=f"src/module_{n:02}.py",cyclomatic=n,cognitive=n) for n in range(1,21)]+[dict(path="docs/conf.py",cyclomatic=1,cognitive=1)]
    scan=dict(component=scope.sonar,branch=scope.target,analysis_at="2026-11-05T12:00:00+00:00",analysis_id="scan-1",
              revision="b"*40,metrics=dict(complexity=211,cognitive_complexity=211),unavailable_metrics=[],files=files)
    generation,_=cache.begin(scope,"sonar")
    assert cache.finish(scope,"sonar",generation,scan)
    viewer=login(board,"reviewer")

    files=viewer.get("/api/measures/quality?project=FRESH&metric=cognitive&folder=src&q=module").json()["files"]

    assert (files["metric"],files["folder"],files["search"])==("cognitive","src","module")
    # The page cuts the list itself, so the data has each file of the folder, the largest first.
    assert len(files["rows"])==20 and [row["name"] for row in files["rows"][:2]]==["src/module_20.py","src/module_19.py"]

def test_quality_counts_the_new_problems_of_each_rule_and_says_when_the_scan_is_old(board,tmp_path,monkeypatch):
    # C-39, AF-090: the page Quality gets the rule bars through the registered Sonar feed.
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    scope=Scope("FRESH","test/other","dev",1,"FRESH-sonar","connector1")
    board.state.test_feed_registry[("FRESH","sonar")]=scope
    scan=dict(component=scope.sonar,branch=scope.target,analysis_at="2026-11-05T12:00:00+00:00",analysis_id="scan-1",
              revision="b"*40,metrics=dict(complexity=7),unavailable_metrics=[],files=[],
              findings=[dict(id="AY-1",rule="python:S1192",severity="MAJOR",status="OPEN",first_seen="2026-11-01T08:00:00+00:00"),
                        dict(id="AY-2",rule="python:S3776",severity="CRITICAL",status="REOPENED",first_seen="2026-08-01T08:00:00+00:00")])
    generation,_=cache.begin(scope,"sonar")
    assert cache.finish(scope,"sonar",generation,scan)
    viewer=login(board,"reviewer")
    def quality():
        return viewer.get("/api/measures/quality").json()

    first=quality()
    # Only AY-1 is new in the 30 days before the scan. AY-2 is older and opened again.
    assert first["families"]==[{"name":"python:S1192","value":1,"share":1.0}]
    measures=next(record["rows"] for record in first["records"] if record["title"]=="Code scan: all measures")
    assert ["Open problems of level CRITICAL","1"] in measures and ["Problems that opened again","AY-2"] in measures
    assert first["warnings"]==[]

    generation,_=cache.begin(scope,"sonar")
    assert not cache.finish(scope,"sonar",generation,error="Sonar read incomplete")

    assert quality()["warnings"]==["The data of the code scan is old: the newest reading failed."]

def test_quality_charts_new_problems_per_thousand_lines_from_the_recorded_scans(board,tmp_path,monkeypatch):
    # C-40, U-54: the page Quality gets the chart through the recorded history of the Sonar feed.
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    cache=Snapshots(tmp_path)
    scope=Scope("FRESH","test/other","dev",1,"FRESH-sonar","connector1")
    board.state.test_feed_registry[("FRESH","sonar")]=scope
    def finding(key):
        return dict(id=key,rule="python:S1192",severity="MAJOR",status="OPEN",first_seen="2026-11-01T08:00:00+00:00")
    for day,keys in ((3,["AY-1"]),(4,["AY-1","AY-2","AY-3"]),(5,["AY-2","AY-3","AY-4"])):
        scan=dict(component=scope.sonar,branch=scope.target,analysis_at=f"2026-11-0{day}T12:00:00+00:00",analysis_id=f"scan-{day}",
                  revision="b"*40,metrics=dict(complexity=7,ncloc=2000.0),unavailable_metrics=[],files=[],findings=[finding(k) for k in keys])
        generation,_=cache.begin(scope,"sonar")
        assert cache.finish(scope,"sonar",generation,scan)
    viewer=login(board,"reviewer")

    charts=viewer.get("/api/measures/quality").json()["charts"]

    # The first scan has no scan before it, so it gives no count of new problems.
    chart=next(chart for chart in charts if chart["title"]=="New code problems for each 1,000 lines")
    assert [(point["when"],point["value"],point["note"]) for point in chart["points"]]==[
        ("2026 Nov 4, 12:00 PM UTC",1.0,"2 new in 2,000 lines"),("2026 Nov 5, 12:00 PM UTC",0.5,"1 new in 2,000 lines")]


def test_revocation_during_protection_cannot_commit_work(board):
    client=login(board,"owner")
    session=board.state.access.session(client.cookies[COOKIE])
    initial=board.state.ledger.list_work("Demo")
    board.state.access.enroll("second-viewer",None,"Demo","owner")  # A second owner, so "owner" may be revoked.
    class Revoker:
        def check_authority(self,db=None):pass
        def prepare(self,*args):board.state.access.revoke("owner","Demo")
        def finish(self,*args):raise AssertionError("A denied write cannot be acknowledged")
    board.state.operator_receipts=Revoker()
    out=client.post("/work",headers=HEADERS,data={"csrf":session["csrf"],"key":"stale-protection",
                           "title":"Revoked write","kind":"todo"})
    assert out.status_code==403
    assert board.state.ledger.list_work("Demo")==initial

def test_roadmap_groups_this_projects_requests_by_state_and_gives_each_dated_one_a_bar(board):
    ledger=board.state.ledger
    dated=ledger.capture("Demo","owner","r1","Plan the launch")
    new=ledger.capture("Demo","owner","r2","Write the notes")
    ledger.schedule("Demo","owner","r3",dated["id"],0,"2026-11-09","2026-11-20")
    owner=login(board,"owner")

    chart=owner.get("/api/roadmap").json()

    # A personal to-do is not on the roadmap, and another project's work is not.
    assert [(g["name"],[r["title"] for r in g["rows"]]) for g in chart["groups"]]==[("New requests",["Plan the launch","Write the notes"])]
    bar,new_bar=chart["groups"][0]["rows"]
    assert (bar["start"],bar["target"],bar["version"],bar["dates"])==("2026-11-09","2026-11-20",1,"9 Nov 2026 to 20 Nov 2026")
    assert bar["width"]==12*chart["day"]
    # A request that nobody planned yet has the day of its creation.
    assert (new_bar["start"],new_bar["target"],new_bar["version"],new_bar["width"])==(new["created_at"][:10],new["created_at"][:10],0,chart["day"])


def test_roadmap_keeps_the_first_planned_days_of_a_request_when_its_days_move(board):
    ledger=board.state.ledger
    work=ledger.capture("Demo","owner","r1","Plan the launch")
    ledger.schedule("Demo","owner","r2",work["id"],0,"2026-11-09","2026-11-20")
    ledger.schedule("Demo","owner","r3",work["id"],1,"2026-11-16","2026-11-27")
    with closing(ledger._connect()) as db, db:  # an agent session started on the request
        db.execute("INSERT INTO agent_sessions(project,work_id,name,purpose,tool,state,started_at,updated_at) "
                   "VALUES ('Demo',?,'gf-a','build','claude','working','2026-11-18T12:00:00+00:00','t')",(work["id"],))
    owner=login(board,"owner")

    row=owner.get("/api/roadmap").json()["groups"][0]["rows"][0]

    assert (row["start"],row["target"])==("2026-11-16","2026-11-27")
    assert (row["planned_start"],row["planned_target"])==("2026-11-09","2026-11-20")
    # The request is not completed.
    assert (row["actual_start"],row["actual_end"])==("2026-11-18",None)


def test_roadmap_zooms_and_lets_a_steward_but_not_a_viewer_set_dates(board):
    ledger=board.state.ledger
    work=ledger.capture("Demo","owner","r1","Plan the launch")
    ledger.schedule("Demo","owner","r2",work["id"],0,"2026-11-09","2026-11-20")
    owner=login(board,"owner")
    viewer=login(board,"second-viewer")

    quarter=owner.get("/api/roadmap?zoom=quarter").json()
    unknown=owner.get("/api/roadmap?zoom=decade")
    seen=viewer.get("/api/roadmap?zoom=quarter").json()

    assert (quarter["zoom"],quarter["day"],quarter["can_plan"])==("quarter",10,True)
    # The page sends this token with a change of dates.
    assert quarter["csrf"]==csrf(board,owner)
    assert unknown.status_code==404
    # A viewer reads the same chart, and the page gives a viewer no date form and no drag.
    assert seen["can_plan"] is False and seen["groups"]==quarter["groups"]


def test_roadmap_today_is_the_readers_day(board):
    board.state.access.set_personal_settings("owner","system","comfortable","Pacific/Kiritimati")
    owner=login(board,"owner")
    board.state.ledger.capture("Demo","owner","r1","Plan the launch")

    chart=owner.get("/api/roadmap").json()

    today=datetime.now(ZoneInfo("Pacific/Kiritimati")).date()
    assert chart["today_label"]==f"{today.day} {today:%b}"


def test_roadmap_dates_are_saved_by_a_steward_through_a_form_with_its_csrf_token(board):
    ledger=board.state.ledger
    work=ledger.capture("Demo","owner","plan","Plan the launch")
    url=f"/api/work/{work['id']}/schedule"
    fields=dict(version="0",start="2026-11-09",target="2026-11-20")
    owner=login(board,"owner")
    viewer=login(board,"second-viewer")

    assert post(owner,url,csrf="expired",key="d0",**fields).status_code==403
    assert post(viewer,url,csrf=csrf(board,viewer),key="d0",**fields).status_code==403
    assert ledger.work_dates("Demo")[work["id"]]["version"]==0  # nobody set the days yet

    saved=post(owner,url,csrf=csrf(board,owner),key="d1",**fields)
    assert (saved.status_code,saved.json())==(200,{})
    assert ledger.work_dates("Demo")=={work["id"]:dict(start="2026-11-09",target="2026-11-20",version=1)}

    # The page shows the reason of a refusal, so the refusal is data and not a board page.
    stale=post(owner,url,csrf=csrf(board,owner),key="d2",**fields)
    assert (stale.status_code,stale.json())==(409,{"detail":"Record changed; reload before trying again"})
    backwards=post(owner,url,csrf=csrf(board,owner),key="d3",version="1",start="2026-11-20",target="2026-11-09")
    assert backwards.status_code==400 and "detail" in backwards.json()

    cleared=post(owner,url,csrf=csrf(board,owner),key="d4",version="1",operation="clear")
    assert cleared.status_code==200
    assert ledger.work_dates("Demo")=={work["id"]:dict(start=None,target=None,version=2)}


def test_custody_revocation_between_prepare_and_commit_holds_work(board):
    from gemba.work.protection import Held
    class Superseded:
        authorized=True
        def prepare(self,*_):
            self.authorized=False
        def check_authority(self,db):
            assert db.in_transaction
            if not self.authorized:raise Held("Superseded live custody generation")
        def finish(self,*_):pytest.fail("A held mutation cannot be acknowledged")
    board.state.operator_receipts=Superseded()
    client=login(board,"owner")
    response=post(client,"/work",kind="todo",title="must remain unsaved",key="superseded",
                  csrf=csrf(board,client))
    assert response.status_code==409
    assert '<p class="error">Held: Superseded live custody generation</p>' in response.text
    assert all(row["title"]!="must remain unsaved" for row in board.state.ledger.list_work("Demo"))

def test_refusals_and_missing_records_render_inside_the_board_shell(board):
    viewer=login(board,"second-viewer")
    refused=viewer.get("/factory/talk",headers={"accept":"text/html","referer":ORIGIN+"/?view=triage"})
    assert refused.status_code==403
    assert '<aside class="rail">' in refused.text and '<p class="error">Access denied</p>' in refused.text
    assert '<p class="more"><a href="/?view=triage">Return to the previous page</a>' in refused.text
    assert viewer.get("/factory/talk").json()=={"detail":"Access denied"}  # API clients keep the JSON body
    missing=viewer.get("/work/999999",headers={"accept":"text/html","referer":"https://elsewhere.example/x"})
    assert missing.status_code==404 and '<p class="error">Record unavailable.</p>' in missing.text
    assert '<a href="/">Return to the previous page</a>' in missing.text  # a foreign referer is never the way back

def test_a_form_sent_without_a_session_is_refused_with_a_sign_in_link(board):
    signed_out=TestClient(board,base_url=ORIGIN)
    response=post(signed_out,"/work",kind="todo",title="sent after the session ended",key="late")
    assert response.status_code==401
    assert '<p class="error">Sign in required</p>' in response.text and '<a href="/login">Sign in</a>' in response.text

def test_the_handbook_page_is_gone(board):
    assert login(board,"owner").get("/handbook").status_code==404

def test_assigning_a_to_do_to_a_viewer_grants_the_viewer_nothing(board):
    ledger=board.state.ledger
    request=ledger.capture("Demo","owner","viewer-request","Read the release notes")
    owner=login(board,"owner")
    assert post(owner,f"/work/{request['id']}/triage",csrf=csrf(board,owner),key="to-viewer",
                version=request["version"],state="todo",owner="second-viewer").status_code==303
    action,=ledger.list_actions("Demo","second-viewer")

    viewer=login(board,"second-viewer")
    response=post(viewer,f"/work/{request['id']}/actions/{action['id']}/complete",csrf=csrf(board,viewer),
                  key="viewer-done",version=action["version"],evidence="read it")

    assert response.status_code==403
    assert ledger.list_actions("Demo","second-viewer")[0]["state"]=="open"

def test_operators_see_how_long_a_saved_record_has_waited_for_the_vault(board, tmp_path):
    from gemba.work.protection import Journal
    journal=Journal(tmp_path/"spool",database=board.state.ledger.path)
    journal.commit("Demo","checkpoint-1","1","checkpoint",{},{"snapshot.json":b"not yet in the vault"})
    with closing(sqlite3.connect(board.state.ledger.path)) as db:
        created,=db.execute("SELECT created_at FROM recovery_events WHERE event='checkpoint-1'").fetchone()

    # The frame of each page shows the count (ui/src/Shell.tsx).
    owner_frame=login(board,"owner").get("/api/shell").json()
    viewer_frame=login(board,"second-viewer").get("/api/shell").json()

    from datetime import datetime
    since=datetime.fromisoformat(created).strftime("%Y %b %-d, %-I:%M %p UTC")
    assert (owner_frame["unprotected"],owner_frame["unprotected_since"])==(1,since)
    assert viewer_frame["unprotected"] is None

def test_triage_records_a_plan_issue_intake_and_duplicate_link(board):
    client=login(board,"owner")
    token=csrf(board,client)
    original=post(client,"/work",csrf=token,key="original",kind="request",start="2026-12-08",target="2026-12-10",title="Add a retry budget").headers["location"]
    copy=post(client,"/work",csrf=token,key="copy",kind="request",start="2026-12-08",target="2026-12-10",title="Retry budget again").headers["location"]
    assert "Next step: A steward decides on the request" in client.get("/api"+original).text
    approval=dict(csrf=token,version=1,state="ready",owner="owner",reason="approved",acceptance="retries stop at the budget")
    assert post(client,original+"/triage",key="no-plan",**approval).status_code==400
    plan={"plan_"+field:"Fixture "+field for field in PLAN_FIELDS}
    assert post(client,original+"/triage",key="ready",**approval,**plan).status_code==303
    intake=dict(csrf=token,key="intake",shepherd="owner",size="small",criteria="tests pass",requirements="one GPU host")
    assert post(client,original+"/issue",**intake).status_code==303
    groups={g["title"]:[(row["label"],row["text"]) for row in g["rows"]] for g in client.get("/api"+original).json()["facts"]}
    assert ("Downstream approver","Fixture downstream_approver") in groups["Approved plan"]
    assert groups["Issue intake"][:2]==[("Shepherd","owner"),("Size","small")]
    number=original.split("/")[-1]
    assert post(client,copy+"/triage",csrf=token,key="duplicate",version=1,state="duplicate",duplicate_of=number,
                reason="same request").status_code==303
    assert client.get("/api"+copy).json()["history"][0]["linked"]==int(number)
    assert "Retry budget again" not in client.get("/api/floor").text

def test_scheduled_work_reuses_the_plan_approved_for_an_earlier_item(board):
    client=login(board,"owner")
    token=csrf(board,client)
    first=post(client,"/work",csrf=token,key="week-1",kind="request",start="2026-12-08",target="2026-12-10",title="Weekly dependency update, week 1").headers["location"]
    second=post(client,"/work",csrf=token,key="week-2",kind="request",start="2026-12-08",target="2026-12-10",title="Weekly dependency update, week 2").headers["location"]
    unplanned=post(client,"/work",csrf=token,key="unplanned",kind="request",start="2026-12-08",target="2026-12-10",title="Never planned").headers["location"]
    approval=dict(csrf=token,version=1,state="ready",owner="owner",reason="approved",acceptance="dependencies are current")
    plan={"plan_"+field:"Weekly "+field for field in PLAN_FIELDS}
    assert post(client,first+"/triage",key="week-1-ready",**approval,**plan).status_code==303
    week_1,week_2=int(first.split("/")[-1]),int(second.split("/")[-1])

    from_unplanned=post(client,second+"/triage",key="reuse-unplanned",**approval,plan_from=unplanned.split("/")[-1])
    reused=post(client,second+"/triage",key="reuse",**approval,plan_from=week_1)
    ledger=board.state.ledger
    altered={field:"Weekly "+field for field in PLAN_FIELDS}|{"slice":"A different slice"}
    with pytest.raises(LedgerConflict):
        ledger.transition("Demo","owner","false-claim",int(unplanned.split("/")[-1]),1,"ready",owner="owner",
                          acceptance="done",plan=altered,plan_from=week_1)

    assert from_unplanned.status_code==422 and "has no approved plan to reuse" in from_unplanned.text
    assert reused.status_code==303
    assert ledger.plan("Demo",week_2)==ledger.plan("Demo",week_1)=={field:"Weekly "+field for field in PLAN_FIELDS}
    reuse=client.get("/api"+second).json()["history"][0]
    assert (reuse["text"],reuse["linked"])==("Moved to: Ready · uses the plan of",week_1)

def test_a_non_ascii_digit_duplicate_target_is_refused_not_a_server_error(board):
    client=login(board,"owner")
    token=csrf(board,client)
    copy=post(client,"/work",csrf=token,key="copy",kind="request",start="2026-12-08",target="2026-12-10",title="Retry budget again").headers["location"]

    response=post(client,copy+"/triage",csrf=token,key="superscript",version=1,state="duplicate",
                  duplicate_of="²",reason="same request")

    assert 400<=response.status_code<500
    assert board.state.ledger.get_work("Demo",int(copy.split("/")[-1]))["state"]!="duplicate"

def test_a_quarantined_record_is_not_shown_as_waiting_for_the_vault(board, tmp_path):
    from gemba.work.protection import Journal
    journal=Journal(tmp_path/"spool",database=board.state.ledger.path)
    journal.commit("Demo","conflict-1","1","checkpoint",{},{"snapshot.json":b"reused event id"})
    with closing(sqlite3.connect(board.state.ledger.path)) as db:
        db.execute("UPDATE recovery_events SET quarantined=1 WHERE event='conflict-1'")
        db.commit()

    assert login(board,"owner").get("/api/shell").json()["unprotected"]==0

def test_the_improvements_page_lists_each_proposal_with_its_measure_and_the_ones_that_wait_for_the_reader(board):
    # autopilot._propose captures an agent's proposal as an "Improvement: " item in Needs a look first, with a "Measure: " line.
    ledger=board.state.ledger
    proposal=ledger.capture("Demo","gf-10-review","proposal","Improvement: Approve baseline-only CI runs",
                            detail="Why: fewer runs\nMeasure: lead_time")
    ledger.transition("Demo","gf-10-review","park",proposal["id"],proposal["version"],"discovery",reason="Waits for the owner")
    with closing(sqlite3.connect(ledger.path)) as db:  # the request that autopilot._fill_forms opens with the proposal
        db.execute("INSERT INTO actions(project,work_id,kind,owner,body,resume_when,state,version,created_at,updated_at) "
                   "VALUES ('Demo',?,'agent','owner','Approve it?','Answer on the item page','open',1,'2026-11-30','2026-11-30')",
                   (proposal["id"],))
        db.commit()
    old=ledger.capture("Demo","gf-11-plan","old","Improvement: Proposed before the measure field")
    ledger.capture("Demo","owner","other","Ordinary request")

    page=login(board,"owner").get("/api/improvements").json()

    # Each "Improvement: " item is a row; the ordinary request is not. A proposal without a known measure says so.
    assert [(row["id"],row["title"],row["measure"]) for row in page["rows"]]==[
        (old["id"],"Proposed before the measure field","No measure named"),
        (proposal["id"],"Approve baseline-only CI runs","Lead time")]
    # Only the parked proposal with an open request to the reader waits for the reader.
    assert page["waiting"]==[{"id":proposal["id"],"title":"Approve baseline-only CI runs"}]

def test_a_message_posted_on_a_work_item_is_shown_on_its_page(board):
    work=board.state.ledger.capture("Demo","owner","message-request","Review the retry budget")["id"]
    viewer=login(board,"second-viewer")
    assert post(viewer,f"/work/{work}/messages",csrf=csrf(board,viewer),key="viewer-note",body="Let me in").status_code==403
    owner=login(board,"owner")
    assert "Post message" in owner.get(f"/api/work/{work}").text

    response=post(owner,f"/work/{work}/messages",csrf=csrf(board,owner),key="note",body="Reviewed the retry budget")

    assert response.status_code==303 and response.headers["location"]==f"/work/{work}?saved={work}"
    assert "Reviewed the retry budget" in viewer.get(f"/api/work/{work}").text
    assert [m["body"] for m in board.state.ledger.messages("Demo",work)]==["Reviewed the retry budget"]

def test_a_person_who_can_hold_a_to_do_replies_on_it_and_replies_read_oldest_first_under_it(board):
    todo=board.state.ledger.capture("Demo","owner","fan-todo","Order the spare fan",kind="todo")["id"]
    request=board.state.ledger.capture("Demo","owner","fan-request","Replace the rack fans")["id"]
    board.state.access.enroll("second-member",password_hash(PASSWORD),"Demo","member",int(time.time())+600)
    owner=login(board,"owner"); member=login(board,"second-member"); viewer=login(board,"second-viewer")

    asked=post(owner,f"/work/{todo}/messages",csrf=csrf(board,owner),key="reply-1",body="Which fan model?")
    answered=post(member,f"/work/{todo}/messages",csrf=csrf(board,member),key="reply-2",body="The <b>120 mm</b> one")
    viewer_reply=post(viewer,f"/work/{todo}/messages",csrf=csrf(board,viewer),key="reply-3",body="Me too")
    too_long=post(member,f"/work/{todo}/messages",csrf=csrf(board,member),key="reply-4",body="x"*16385)
    member_on_request=post(member,f"/work/{request}/messages",csrf=csrf(board,member),key="reply-5",body="Not a to-do")

    assert asked.status_code==answered.status_code==303
    assert answered.headers["location"]==f"/work/{todo}?saved={todo}#replies"
    # The same role rules as the to-do itself: a viewer reads replies, and a member's reply is only for a to-do.
    assert viewer_reply.status_code==403 and member_on_request.status_code==403
    assert too_long.status_code==400
    assert [m["body"] for m in board.state.ledger.messages("Demo",todo)]==["Which fan model?","The <b>120 mm</b> one"]
    page=viewer.get(f"/api/work/{todo}").json()
    # The page draws the body as text, so the board sends it as the person wrote it.
    assert [(m["speaker"],m["body"]) for m in page["messages"]]==[("owner","Which fan model?"),("second-member","The <b>120 mm</b> one")]
    assert re.fullmatch(r"\d{4} [A-Z][a-z]{2} \d{1,2}, \d{1,2}:\d{2} [AP]M UTC",page["messages"][0]["when"])
    assert page["message_form"] is None
    reply_form=member.get(f"/api/work/{todo}").json()["message_form"]
    assert (reply_form["title"],reply_form["action"])==("Post reply",f"/work/{todo}/messages")

def test_a_private_message_is_shown_only_to_its_speaker(board):
    work=board.state.ledger.list_work("Demo")[0]["id"]
    board.state.ledger.post_message("Demo","owner","private-note",work,"Owner-only context",visibility="private")

    assert "Owner-only context" in login(board,"owner").get(f"/api/work/{work}").text
    assert "Owner-only context" not in login(board,"second-viewer").get(f"/api/work/{work}").text

def test_evidence_is_linked_by_location_and_checksum_and_a_bad_checksum_is_refused_with_its_reason(board):
    work=board.state.ledger.list_work("Demo")[0]["id"]
    digest=hashlib.sha256(b"synthetic evidence bytes").hexdigest()
    link=dict(uri="vault://Demo/evidence/run-1.log",sha256=digest,scope="project")
    viewer=login(board,"second-viewer")
    assert post(viewer,f"/work/{work}/artifacts",csrf=csrf(board,viewer),key="viewer-link",**link).status_code==403
    owner=login(board,"owner")

    refused=post(owner,f"/work/{work}/artifacts",csrf=csrf(board,owner),key="bad-link",**link|{"sha256":digest.upper()})
    accepted=post(owner,f"/work/{work}/artifacts",csrf=csrf(board,owner),key="link",**link)

    assert refused.status_code==400 and "lowercase hex SHA-256" in refused.text
    assert accepted.status_code==303
    [stored]=board.state.ledger.artifacts("Demo",work)
    assert (stored["uri"],stored["sha256"],stored["scope"],stored["actor"])==(link["uri"],digest,"project","owner")
    page=viewer.get(f"/api/work/{work}").text
    assert link["uri"] in page and digest in page

def test_triage_plans_delivery_and_names_a_child_outcome_and_a_viewer_cannot(board):
    owner=login(board,"owner")
    token=csrf(board,owner)
    parent=post(owner,"/work",csrf=token,key="parent",kind="request",start="2026-12-08",target="2026-12-10",title="Ship the retry budget").headers["location"]
    child=post(owner,"/work",csrf=token,key="child",kind="request",start="2026-12-08",target="2026-12-10",title="Measure retries").headers["location"].split("/")[-1]
    viewer=login(board,"second-viewer")

    by_viewer=post(viewer,parent+"/delivery",csrf=csrf(board,viewer),key="viewer-plan",kind="service",verifier_role="QA")
    software_without_repo=post(owner,parent+"/delivery",csrf=token,key="no-repo",kind="software",verifier_role="QA",external="yes")
    planned=post(owner,parent+"/delivery",csrf=token,key="plan",kind="service",verifier_role="QA")
    not_a_number=post(owner,parent+"/children",csrf=token,key="superscript",child="²",outcome="retries measured")
    linked=post(owner,parent+"/children",csrf=token,key="link",child=child,required="yes",outcome="retries measured")

    assert by_viewer.status_code==403
    assert software_without_repo.status_code==409 and "enrolled repository" in software_without_repo.text
    assert (planned.status_code,planned.headers["location"])==(303,parent+"?saved="+parent.split("/")[-1])
    assert not_a_number.status_code==400
    assert linked.status_code==303
    delivery=viewer.get("/api"+parent).json()["facts"][-1]
    assert delivery["title"]=="Delivery" and delivery["rows"]==[
        {"label":"Plan","text":"Service delivery · independent verifier role QA · no upstream delivery receipt · no waivers",
         "href":None,"block":False},
        {"label":f"Child GF-{child}","text":"retries measured · required · pending · revision none · no evidence",
         "href":f"/work/{child}","block":False}]

def test_a_parent_closes_only_after_its_reopened_child_is_accepted_again_and_closing_releases_its_recovery_holds(board, tmp_path):
    from gemba.work.protection import Journal
    board.state.access.enroll("checker",password_hash(PASSWORD),"Demo","member",int(time.time())+3600)
    wf=board.state.workflow
    wf.set_capacity("Demo","principal","cap-qa","QA",1)
    wf.enroll_agent("Demo","principal","enroll-checker","checker",role="QA",provider="fixture",account="account",
                    session="session/checker",sponsor="checker")
    owner=login(board,"owner")
    token=csrf(board,owner)
    parent=post(owner,"/work",csrf=token,key="parent",kind="request",start="2026-12-08",target="2026-12-10",title="Ship the retry budget").headers["location"]
    parent_id=parent.split("/")[-1]
    child=post(owner,"/work",csrf=token,key="child",kind="request",start="2026-12-08",target="2026-12-10",title="Measure retries").headers["location"].split("/")[-1]
    assert post(owner,parent+"/delivery",csrf=token,key="plan",kind="service",verifier_role="QA").status_code==303
    assert post(owner,parent+"/children",csrf=token,key="link",child=child,required="yes",outcome="retries measured").status_code==303
    plan={"plan_"+field:"Fixture "+field for field in PLAN_FIELDS}
    version=board.state.ledger.get_work("Demo",int(parent_id))["version"]
    assert post(owner,parent+"/triage",csrf=token,key="ready",version=version,state="ready",owner="owner",reason="approved",
                acceptance="retries stop at the budget",**plan).status_code==303
    # Independent reviews arrive as protected journal records. The vault acknowledgement has its own tests;
    # here each record is marked with the sealed receipt that acknowledgement leaves.
    journal=Journal(tmp_path/"spool",database=board.state.ledger.path)
    review=dict(verifier="checker",verifier_sponsor="checker",author="maker",author_sponsor="maker",accepted=True,revision="r1")
    journal.commit("Demo","child-review",child,"independent_qa",dict(review,outcome="retries measured"),{"review.txt":b"passed"})
    journal.commit("Demo","parent-review",parent_id,"independent_qa",dict(review,outcome="retries stop at the budget"),{"review.txt":b"passed"})
    with closing(sqlite3.connect(board.state.ledger.path)) as db:
        db.execute("UPDATE recovery_events SET state='PROTECTED',signed_receipt=X'EE'")
        db.commit()
    checker=login(board,"checker")
    close=dict(csrf=token,revision="r1",acceptance_event="parent-review")

    accepted=post(checker,f"{parent}/children/{child}/accept",csrf=csrf(board,checker),key="accept",revision="r1",evidence="child-review")
    reopened=post(owner,f"{parent}/children/{child}/reopen",csrf=token,key="reopen",reason="the retry count drifted")
    while_reopened=post(owner,parent+"/close",key="close-early",**close)
    journal.commit("Demo","child-review-2",child,"independent_qa",dict(review,outcome="retries measured"),{"review.txt":b"passed again"})
    with closing(sqlite3.connect(board.state.ledger.path)) as db:
        db.execute("UPDATE recovery_events SET state='PROTECTED',signed_receipt=X'EE' WHERE event='child-review-2'")
        db.commit()
    accepted_again=post(checker,f"{parent}/children/{child}/accept",csrf=csrf(board,checker),key="accept-2",revision="r1",evidence="child-review-2")
    closed=post(owner,parent+"/close",key="close",**close)

    assert accepted.status_code==303 and reopened.status_code==303
    assert while_reopened.status_code==409 and "Child outcome, integrated revision or disposition is incomplete" in while_reopened.text
    assert accepted_again.status_code==303
    assert (closed.status_code,closed.headers["location"])==(303,parent+"?saved="+parent.split("/")[-1])
    assert board.state.ledger.get_work("Demo",int(parent_id))["state"]=="done"
    delivery=owner.get("/api"+parent).json()["facts"][-1]["rows"]
    assert {"label":"Closed","text":"At revision r1 by owner · independent acceptance parent-review","href":None,"block":False} in delivery
    with closing(sqlite3.connect(board.state.ledger.path)) as db:
        holds=db.execute("SELECT holder,released_by,released_at IS NOT NULL FROM recovery_pins WHERE work=?",(parent_id,)).fetchall()
    assert holds==[("open-work","owner",1)]

def test_only_the_steward_disposes_of_a_child_or_closes_the_parent_and_the_refusal_says_why(board):
    board.state.access.enroll("checker",password_hash(PASSWORD),"Demo","member",int(time.time())+3600)
    owner=login(board,"owner")
    token=csrf(board,owner)
    parent=post(owner,"/work",csrf=token,key="parent",kind="request",start="2026-12-08",target="2026-12-10",title="Ship the retry budget").headers["location"]
    child=post(owner,"/work",csrf=token,key="child",kind="request",start="2026-12-08",target="2026-12-10",title="Polish the retry log").headers["location"].split("/")[-1]
    assert post(owner,parent+"/delivery",csrf=token,key="plan",kind="service",verifier_role="QA").status_code==303
    assert post(owner,parent+"/children",csrf=token,key="link",child=child,outcome="tidier log").status_code==303
    member=login(board,"checker")
    cancel=dict(revision="r1",reason="not needed for this release",scope="this release")

    by_member=post(member,f"{parent}/children/{child}/dispose",csrf=csrf(board,member),key="member-cancel",**cancel)
    close_by_member=post(member,parent+"/close",csrf=csrf(board,member),key="member-close",revision="r1",acceptance_event="review")
    by_steward=post(owner,f"{parent}/children/{child}/dispose",csrf=token,key="cancel",**cancel)

    assert by_member.status_code==409 and "Only the enrolled steward can dispose" in by_member.text
    assert close_by_member.status_code==409 and "Current steward" in close_by_member.text
    assert by_steward.status_code==303
    assert owner.get("/api"+parent).json()["facts"][-1]["rows"][1]=={
        "label":f"Child GF-{child}","href":f"/work/{child}","block":False,
        "text":"tidier log · optional · cancelled · revision r1 · not needed for this release · owner · scope this release"}

def test_verifying_recovery_from_an_invalidated_delivery_is_refused_with_its_reason_without_a_trusted_upstream_signer(board):
    ledger=board.state.ledger
    owner=login(board,"owner")
    token=csrf(board,owner)
    request=ledger.capture("Demo","owner","remediate","Remediate the release",kind="request")
    assert post(owner,f"/work/{request['id']}/triage",csrf=token,key="assign",version=request["version"],state="todo",
                owner="owner",reason="remediate").status_code==303
    action,=[a for a in ledger.list_actions("Demo","owner") if a["work_id"]==request["id"]]
    viewer=login(board,"second-viewer")

    by_viewer=post(viewer,f"/work/{request['id']}/actions/{action['id']}/recovery",csrf=csrf(board,viewer),key="viewer",event="recovered")
    by_owner=post(owner,f"/work/{request['id']}/actions/{action['id']}/recovery",csrf=token,key="recover",event="recovered")

    assert by_viewer.status_code==403
    assert by_owner.status_code==409 and "Only the assigned owner can verify this recovery" in by_owner.text
    assert [a["state"] for a in ledger.list_actions("Demo","owner") if a["id"]==action["id"]]==["open"]

def test_a_signed_upstream_failure_after_delivery_opens_one_follow_up_linked_to_the_delivery_receipt(tmp_path):
    from base64 import b64encode
    from gemba.work.protection import Journal
    from gemba.measures.quality import Quality
    from quality_fixtures import SOURCE,SUITE,TestSigning
    # An HMAC stand-in for the upstream release signer, made for this test; production configures a GPG keyring.
    signer=TestSigning()
    app=create_app(root=tmp_path/"state",project="Demo",origin=ORIGIN,
                   upstream_crypto=signer,upstream_signer="upstream-release")
    wf,ledger,access=app.state.workflow,app.state.ledger,app.state.access
    wf.register_project("Demo","principal","register",revision=1,steward="owner",repos=["example/project"],hosts=[])
    wf.set_capacity("Demo","principal","cap-qa","QA",1)
    wf.enroll_agent("Demo","principal","enroll-checker","checker",role="QA",provider="fixture",account="account",
                    session="session/checker",sponsor="checker")
    access.enroll("owner",password_hash(PASSWORD),"Demo","owner")
    access.enroll("checker",password_hash(PASSWORD),"Demo","member",int(time.time())+3600)
    parent=ledger.capture("Demo","owner","parent","Ship the retry budget",kind="request")["id"]
    r1="1"*40
    wf.plan_delivery("Demo","owner","plan",parent,kind="software",verifier_role="QA",repo="example/project",target="main")
    ledger.transition("Demo","owner","ready",parent,1,"ready",owner="owner",acceptance="retries stop at the budget",
                      plan=dict.fromkeys(PLAN_FIELDS,"Fixture plan"))
    # Upstream receipts arrive as protected journal records; each is marked with the sealed receipt the vault leaves.
    journal=Journal(tmp_path/"spool",database=ledger.path)
    journal.commit("Demo","review",str(parent),"independent_qa",dict(revision=r1,accepted=True,outcome="retries stop at the budget",
                   verifier="checker",verifier_sponsor="checker",author="maker",author_sponsor="maker"),{"review.txt":b"passed"})
    released={"kind":"gemba_upstream_delivery_v1","project":"Demo","work":parent,"repo":"example/project","target":"main",
              "revision":r1,"manifest":{},"upstream_receipt":"release/1","conditional":True}
    journal.commit("Demo","release",str(parent),"external_delivery",dict(revision=r1,delivered=True,upstream_receipt="release/1",
                   repo="example/project",target="main",upstream_approved=True,
                   atomic_policy_receipt=b64encode(signer.sign(released,"upstream-release")).decode()),{"receipt.txt":b"released"})
    failure={"kind":"gemba_upstream_invalidation_v1","project":"Demo","work":parent,"repo":"example/project","target":"main",
             "revision":r1,"delivery_event":"release","reason":"Release withdrawn after a crash report","source_id":"upstream/withdrawal-1"}
    journal.commit("Demo","withdrawal",str(parent),"upstream_invalidation",dict(revision=r1,reason=failure["reason"],
                   source_id=failure["source_id"],signed_source_receipt=b64encode(signer.sign(failure,"upstream-release")).decode()),
                   {"notice.txt":b"withdrawn"})
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("UPDATE recovery_events SET state='PROTECTED',signed_receipt=X'EE'")
        db.commit()
    owner=login(app,"owner")
    token=csrf(app,owner)
    before_gate=post(owner,f"/work/{parent}/close",csrf=token,key="before-gate",revision=r1,acceptance_event="review",
                     delivery_event="release")
    # The parent closes only once its QA gate passes for the released revision.
    quality=Quality(ledger)
    quality.enroll("Demo","owner","qa","example/project","main",1,dict(required=["unit"],feeds=["ingest"],
                   verifiers=["qa-bot"],approvers=[],human_approvals=0,delivery="source",staging_days=0))
    quality.qualify_verifier("Demo","ingest","qualify","example/project","qa-bot","qa-bot-1",cases=SUITE)
    for kind,name,data in (("head","target",SOURCE),("diff","target",dict(patch="")),
                           ("check","unit",dict(attempt=1,run_id="R1",verdict="success")),
                           ("verification","qa-bot",dict(sponsor="verifier",scope_reviewed=True,behavior_verified=True,
                                weakening_resolved=True,qualified=True,evidence="reproduced",version="qa-bot-1"))):
        quality.observe("Demo","ingest","qa-"+kind,"example/project","main",kind=kind,name=name,head=r1,revision=1,
                        at="2026-11-07T10:00:00+00:00",data=data)
    quality.gate("Demo","ingest","gate",parent,"example/project","main",head=r1,resolver="owner",
                 next_check="2099-01-01T00:00:00+00:00")
    assert post(owner,f"/work/{parent}/close",csrf=token,key="close",revision=r1,acceptance_event="review",
                delivery_event="release").status_code==303
    assert before_gate.status_code==409 and "not the ones the QA gate last passed" in before_gate.text
    assert "Record a later upstream failure" in owner.get(f"/api/work/{parent}").text
    checker=login(app,"checker")
    invalidate=dict(revision=r1,event="withdrawal",owner="checker",next_check="2099-01-01T09:00")

    by_member=post(checker,f"/work/{parent}/invalidate",csrf=csrf(app,checker),key="member",**invalidate)
    to_stranger=post(owner,f"/work/{parent}/invalidate",csrf=token,key="stranger",**invalidate|{"owner":"nobody"})
    opened=post(owner,f"/work/{parent}/invalidate",csrf=token,key="invalidate",**invalidate)
    again=post(owner,f"/work/{parent}/invalidate",csrf=token,key="same-notice",**invalidate)

    assert by_member.status_code==409 and "The steward must assign an owner and future recheck" in by_member.text
    assert to_stranger.status_code==422 and "remediation owner must be someone enrolled" in to_stranger.text
    assert (opened.status_code,again.status_code)==(303,303)
    follow_up,=[a for a in ledger.list_actions("Demo") if a["kind"]=="wf_invalidation"]
    assert (follow_up["owner"],follow_up["state"],follow_up["due_at"])==("checker","open","2099-01-01T09:00:00.000000+00:00")
    assert follow_up["body"]=="Release withdrawn after a crash report · original delivery receipt release"
    assert ledger.get_work("Demo",parent)["state"]=="done"
    page=checker.get(f"/api/work/{parent}").json()
    assert {"label":"Closed","text":"At revision "+r1+" by owner · independent acceptance review · delivery receipt release",
            "href":None,"block":False} in page["facts"][-1]["rows"]
    # The remediation owner verifies the recovery on the follow-up action.
    [action]=[a for a in page["actions"] if a["body"]==follow_up["body"]]
    assert [f["title"] for f in action["forms"]]==["Verify recovery"]

def test_delivery_returns_a_receipt_and_an_observation_recorded_after_closure(board, tmp_path):
    from gemba.work.protection import Journal
    from gemba.pages.settings_overview import when
    board.state.access.enroll("checker",password_hash(PASSWORD),"Demo","member",int(time.time())+3600)
    wf,ledger=board.state.workflow,board.state.ledger
    wf.set_capacity("Demo","principal","cap-qa","QA",1)
    wf.enroll_agent("Demo","principal","enroll-checker","checker",role="QA",provider="fixture",account="account",
                    session="session/checker",sponsor="checker")
    parent=ledger.capture("Demo","owner","parent","Ship the retry budget",kind="request")["id"]
    wf.plan_delivery("Demo","owner","plan",parent,kind="service",verifier_role="QA",external=False)
    ledger.transition("Demo","owner","ready",parent,1,"ready",owner="owner",acceptance="retries stop at the budget",
                      plan=dict.fromkeys(PLAN_FIELDS,"Fixture plan"))
    # The independent review arrives as a protected journal record, marked with the sealed receipt the vault leaves.
    Journal(tmp_path/"spool",database=ledger.path).commit("Demo","review",str(parent),"independent_qa",dict(revision="r1",
        accepted=True,outcome="retries stop at the budget",verifier="checker",verifier_sponsor="checker",author="maker",
        author_sponsor="maker"),{"review.txt":b"passed"})
    with closing(sqlite3.connect(ledger.path)) as db:
        db.execute("UPDATE recovery_events SET state='PROTECTED',signed_receipt=X'EE'")
        db.commit()
    owner=login(board,"owner")
    token=csrf(board,owner)
    checker=login(board,"checker")
    viewer=login(board,"second-viewer")
    seen="Checked the dashboard on Monday: retries stayed under the budget for 3 days"

    before_delivery=post(checker,f"/work/{parent}/observations",csrf=csrf(board,checker),key="early",observation=seen)
    closed=post(owner,f"/work/{parent}/close",csrf=token,key="close",revision="r1",acceptance_event="review")
    nothing_yet=viewer.get(f"/api/work/{parent}").json()["facts"][-1]["rows"]
    by_viewer=post(viewer,f"/work/{parent}/observations",csrf=csrf(board,viewer),key="viewer",observation=seen)
    observed=post(checker,f"/work/{parent}/observations",csrf=csrf(board,checker),key="observe",observation=seen)

    assert before_delivery.status_code==409 and "Record an observation once the parent is delivered" in before_delivery.text
    assert closed.status_code==303
    assert [row["label"] for row in nothing_yet]==["Plan","Closed"]
    assert by_viewer.status_code==403
    assert observed.status_code==303
    [recorded]=wf.delivery("Demo",parent)["observations"]
    assert (recorded["observer"],recorded["observation"])==("checker",seen)
    assert viewer.get(f"/api/work/{parent}").json()["facts"][-1]["rows"][-1]=={
        "label":f"Observed · checker · {when(recorded['observed_at'])}","text":seen,"href":None,"block":False}

def test_qa_gate_reads_the_ci_feed_and_a_same_head_rerun_failure_reopens_one_resolver_action(board,tmp_path,monkeypatch):
    from datetime import datetime, timezone
    from quality_fixtures import SUITE
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    scope=Scope("Demo","example/project","dev",1,"Demo-sonar","connector1")
    board.state.test_feed_registry[("Demo","github_checks")]=scope
    quality=board.state.quality
    work=board.state.ledger.capture("Demo","owner","qa-work","Fix login",kind="request")
    board.state.workflow.plan_delivery("Demo","owner","qa-plan",work["id"],kind="software",verifier_role="qa",
                                       repo="example/project",target="dev")
    quality.enroll("Demo","owner","qa-policy","example/project","dev",1,dict(required=["unit"],feeds=["owner"],
                   verifiers=["qa-bot"],approvers=["reviewer"],human_approvals=1,delivery="source",staging_days=0))
    # The CI feed carries only check runs. The rest of the evidence arrives from its own sources.
    head="a"*40; at=datetime.now(timezone.utc).isoformat()
    quality.observe("Demo","owner","qa-head","example/project","dev",kind="head",name="target",head=head,revision=1,at=at,
                    data=dict(author="maker",sponsor="sponsor",requester="requester",requester_sponsor="requester",
                              contributors=["maker"],contributor_sponsors={"maker":"sponsor"},contributors_complete=True,fork=False))
    quality.observe("Demo","owner","qa-diff","example/project","dev",kind="diff",name="target",head=head,revision=1,at=at,
                    data=dict(patch=""))
    quality.qualify_verifier("Demo","owner","qa-qualify","example/project","qa-bot","qa-bot-1.0",cases=SUITE)
    quality.observe("Demo","owner","qa-verify","example/project","dev",kind="verification",name="qa-bot",head=head,revision=1,at=at,
                    data=dict(sponsor="verifier",scope_reviewed=True,behavior_verified=True,weakening_resolved=True,
                              qualified=True,evidence="diff/reproduced",version="qa-bot-1.0"))
    quality.observe("Demo","owner","qa-review","example/project","dev",kind="review",name="reviewer",head=head,revision=1,at=at,
                    data=dict(sponsor="reviewer",principal_type="human",verdict="approved"))
    client=login(board,"owner")
    first=Snapshots(tmp_path,clock=lambda:time.time()-120)
    generation,_=first.begin(scope,"github_checks")
    assert first.finish(scope,"github_checks",generation,dict(repo="example/project",target="dev",head=head,
                        runs=[dict(name="unit",id=101,status="completed",conclusion="success",completed_at=at)]))

    passed=post(client,f"/work/{work['id']}/qa-gate",csrf=csrf(board,client),key="gate-1")
    readiness_after_pass=quality.readiness("Demo","example/project","dev",head=head)
    rerun=Snapshots(tmp_path,clock=lambda:time.time()-60)
    generation,_=rerun.begin(scope,"github_checks")
    assert rerun.finish(scope,"github_checks",generation,dict(repo="example/project",target="dev",head=head,
                        runs=[dict(name="unit",id=102,status="completed",conclusion="failure",completed_at=at)]))
    failed=post(client,f"/work/{work['id']}/qa-gate",csrf=csrf(board,client),key="gate-2")

    assert passed.status_code==303 and readiness_after_pass["eligible"] is True
    assert failed.status_code==303
    gates=[a for a in board.state.ledger.list_actions("Demo") if a["kind"]=="qa_gate"]
    assert len(gates)==1 and gates[0]["state"]=="open" and gates[0]["owner"]=="owner" and gates[0]["due_at"]
    assert gates[0]["body"]=="Required upstream check unavailable or unsuccessful: unit"
    assert [a["data"]["run_id"] for a in quality.attempts("Demo","example/project","dev",head=head,check="unit")]==["101","102"]
    page=client.get(f"/api/work/{work['id']}").text
    assert "Required upstream check unavailable or unsuccessful: unit" in page
    assert "Run QA gate on the latest CI checks" in page

def test_a_package_qa_gate_checks_the_manifest_its_staging_evidence_names(board,tmp_path,monkeypatch):
    from datetime import datetime, timedelta, timezone
    from gemba.measures.feeds import Scope, Snapshots
    from quality_fixtures import SUITE
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    scope=Scope("Demo","example/project","dev",1,"Demo-sonar","connector1")
    board.state.test_feed_registry[("Demo","github_checks")]=scope
    quality=board.state.quality
    work=board.state.ledger.capture("Demo","owner","qa-work","Release wheel",kind="request")
    board.state.workflow.plan_delivery("Demo","owner","qa-plan",work["id"],kind="software",verifier_role="qa",
                                       repo="example/project",target="dev")
    quality.enroll("Demo","owner","qa-policy","example/project","dev",1,dict(required=["unit"],feeds=["owner"],
                   verifiers=["qa-bot"],approvers=["reviewer"],human_approvals=1,delivery="package",
                   platforms=["linux"],staging_days=3))
    head="a"*40; at=datetime.now(timezone.utc).isoformat()
    manifest={"wheel":"sha256:"+"b"*64}
    four_days_ago=(datetime.now(timezone.utc)-timedelta(days=4)).isoformat()
    evidence=[("head","target",dict(author="maker",sponsor="sponsor",requester="requester",requester_sponsor="requester",
                                     contributors=["maker"],contributor_sponsors={"maker":"sponsor"},
                                     contributors_complete=True,fork=False)),
              ("diff","target",dict(patch="")),
              ("verification","qa-bot",dict(sponsor="verifier",scope_reviewed=True,behavior_verified=True,
                                            weakening_resolved=True,qualified=True,evidence="diff/reproduced",
                                            version="qa-bot-1.0")),
              ("review","reviewer",dict(sponsor="reviewer",principal_type="human",verdict="approved")),
              ("artifact","linux",dict(manifest=manifest,tested_sha=head,platform="linux",verifier="qa-bot",
                                       sponsor="verifier",build_id="build-7",receipt="staging-7",
                                       qualified_at=four_days_ago))]
    quality.qualify_verifier("Demo","owner","qa-qualify","example/project","qa-bot","qa-bot-1.0",cases=SUITE)
    for kind,name,data in evidence:
        quality.observe("Demo","owner","qa-"+kind,"example/project","dev",kind=kind,name=name,head=head,revision=1,
                        at=at,data=data)
    feed=Snapshots(tmp_path,clock=lambda:time.time()-60)
    generation,_=feed.begin(scope,"github_checks")
    assert feed.finish(scope,"github_checks",generation,dict(repo="example/project",target="dev",head=head,
                       runs=[dict(name="unit",id=101,status="completed",conclusion="success",completed_at=at)]))
    client=login(board,"owner")

    response=post(client,f"/work/{work['id']}/qa-gate",csrf=csrf(board,client),key="gate-1")

    assert response.status_code==303
    gate=[e for e in board.state.ledger.events("Demo",work["id"]) if e["command"]=="qa_gate"][-1]
    assert gate["payload"]["readiness"]["reasons"]==[]
    assert gate["payload"]["readiness"]["condition"]["manifest"]==manifest
    assert not [a for a in board.state.ledger.list_actions("Demo") if a["kind"]=="qa_gate"]

def test_qa_gate_refuses_visibly_without_a_delivery_plan_or_a_fresh_ci_feed(board,tmp_path,monkeypatch):
    from gemba.measures.feeds import Scope, Snapshots
    monkeypatch.setenv("GEMBA_FEEDS",str(tmp_path))
    scope=Scope("Demo","example/project","dev",1,"Demo-sonar","connector1")
    board.state.test_feed_registry[("Demo","github_checks")]=scope
    unplanned=board.state.ledger.capture("Demo","owner","qa-unplanned","Fix signup",kind="request")
    planned=board.state.ledger.capture("Demo","owner","qa-planned","Fix login",kind="request")
    board.state.workflow.plan_delivery("Demo","owner","qa-plan",planned["id"],kind="software",verifier_role="qa",
                                       repo="example/project",target="dev")
    board.state.quality.enroll("Demo","owner","qa-policy","example/project","dev",1,dict(required=["unit"],feeds=["owner"],
                               verifiers=["qa-bot"],approvers=["reviewer"],human_approvals=1,delivery="source",staging_days=0))
    client=login(board,"owner")

    no_plan=post(client,f"/work/{unplanned['id']}/qa-gate",csrf=csrf(board,client),key="gate-unplanned")
    no_feed=post(client,f"/work/{planned['id']}/qa-gate",csrf=csrf(board,client),key="gate-no-feed")
    old=Snapshots(tmp_path,clock=lambda:time.time()-3600)
    generation,_=old.begin(scope,"github_checks")
    assert old.finish(scope,"github_checks",generation,dict(repo="example/project",target="dev",head="a"*40,
                      runs=[dict(name="unit",id=101,status="completed",conclusion="success",completed_at=None)]))
    stale_feed=post(client,f"/work/{planned['id']}/qa-gate",csrf=csrf(board,client),key="gate-stale")

    assert no_plan.status_code==409 and "Plan this work order's software delivery" in no_plan.text
    assert no_feed.status_code==409 and "The CI check feed is unavailable" in no_feed.text
    assert stale_feed.status_code==409 and "The CI check feed is stale" in stale_feed.text
    assert "Run QA gate on the latest CI checks" not in client.get(f"/api/work/{unplanned['id']}").text
    assert [a for a in board.state.ledger.list_actions("Demo") if a["kind"]=="qa_gate"]==[]
    with closing(board.state.ledger._connect()) as db:
        assert db.execute("select count(*) from qa_facts where kind='check'").fetchone()[0]==0
