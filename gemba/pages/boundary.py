"""What the board does to each request before and after its route: the checks at the boundary, the session, the
security headers, and the page or the JSON answer of a refusal. create_app (web.py) calls install(app)."""
import html
from datetime import timezone
import sqlite3
from urllib.parse import urlsplit

from fastapi.exception_handlers import http_exception_handler
from fastapi.responses import HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from gemba.accounts.access import PolicyError
from gemba.pages import settings_overview
from gemba.pages.board import RECEIPT_HELD
from gemba.work.ledger import LedgerConflict, LedgerInvalid, LedgerNotFound
from gemba.work.protection import Held

# A visitor opens these paths before the sign-in: the sign-in page, its script and the two steps of a passkey sign-in.
SIGN_IN_PATHS=("/login","/login/passkey.js","/login/challenge","/login/passkey","/setup")


# The forms that are not a small form of text: the content type and the largest size in bytes. Each other form
# is application/x-www-form-urlencoded and has 32768 bytes or less.
LARGE_FORMS={"/plans":("multipart/form-data",64*1024*1024),"/api/code/save":("application/x-www-form-urlencoded",4*1024*1024),
             "/api/code/preview":("application/x-www-form-urlencoded",4*1024*1024)}


def scope_changed(request):
    # The session ended, switched project, rotated its form token or lost read access since the request began.
    board=request.app.state.board
    session,expected=request.state.session,request.state.project
    current=board.access.session(request.cookies.get(board.session_cookie))
    return (not current or current["project"]!=expected or current["csrf"]!=session["csrf"] or
            expected not in board.visible_projects(session["name"]) or not board.access.allows(session["name"],expected,"read"))

def refused_at_boundary(request):
    """The answer to a request that the board refuses before it reads the session, or None."""
    origin=request.app.state.board.origin
    # Direct legacy LAN bookmarks must reach HTTPS before asking for a password.
    if request.method=="GET" and request.url.path!="/healthz" and request.headers.get("host","").lower()!=urlsplit(origin).netloc.lower():
        return RedirectResponse(origin+request.url.path+("?"+request.url.query if request.url.query else ""),303)
    if request.method!="POST":
        return None
    if request.headers.get("origin")!=origin:
        # The browser sent the form from another address, for example 127.0.0.1 or another port of a tunnel.
        return HTMLResponse(f'The board accepts a form only from its own address. Open <a href="{origin}">{origin}</a> '
                            "and send the form again. To use another address, start the board with the option "
                            "--origin and that address.",status_code=403)
    kind,limit=LARGE_FORMS.get(request.url.path,("application/x-www-form-urlencoded",32768))
    if request.headers.get("content-type","").split(";")[0]!=kind:
        return HTMLResponse("Form data required",status_code=415)
    size=request.headers.get("content-length","")
    if not size.isdigit() or len(size)>10 or int(size)>limit:
        return HTMLResponse("Form exceeds limit. Go back, shorten the text and send it again.",status_code=413)
    return None

def open_session(request):
    """Read the session into request.state. A session without a project opens the primary or its first project."""
    board=request.app.state.board
    access,primary=board.access,board.primary
    token=request.cookies.get(board.session_cookie)
    session=access.session(token)
    choices=board.visible_projects(session["name"]) if session else []
    if session and session["project"] is None and choices:
        initial=primary if primary in choices else choices[0]
        access.select_project(token,session["csrf"],None,initial)
        session=access.session(token)
    request.state.session=session
    request.state.projects=choices
    # Times on every page are shown in the reader's own zone (personal settings), UTC until they choose one.
    settings_overview.READER_ZONE.set(settings_overview.zone(access.personal_settings(session["name"])["timezone"])
                                      if session else timezone.utc)
    request.state.project=session["project"] if session and session["project"] in choices else None
    return session

async def finished_receipt(request,response):
    """The response after the operator receipt of a command is finished, or a refusal when it is held."""
    receipt=getattr(request.state,"receipt",None)
    if not receipt or not 200<=response.status_code<400:
        return response
    try:
        await run_in_threadpool(request.app.state.operator_receipts.finish,*receipt)
    except (Held,RuntimeError,OSError,LedgerConflict):
        return HTMLResponse(RECEIPT_HELD,status_code=503)
    return response

def add_security_headers(request,response):
    # A bundle file has a hash of its content in its name and holds no board data, so the browser can keep it.
    bundle_file=request.url.path.startswith("/ui/assets/") and response.status_code==200
    response.headers["Cache-Control"]="private, max-age=31536000, immutable" if bundle_file else "no-store"
    response.headers["X-Content-Type-Options"]="nosniff"
    response.headers["Referrer-Policy"]="same-origin"
    # A file of the project that the Code page shows has a stricter policy of its own (project_routes.py, code_raw).
    # frame-src: the Code page shows a PDF of the project in a frame.
    response.headers.setdefault("Content-Security-Policy","default-src 'none'; script-src 'self'; connect-src 'self'; style-src 'self' 'unsafe-inline'; "
                                "form-action 'self'; frame-ancestors 'none'; base-uri 'none'; img-src 'self'; frame-src 'self'")

async def boundary(request,call_next):
    refused=refused_at_boundary(request)
    if refused is not None:
        return refused
    session=open_session(request)
    if request.url.path not in ("/healthz",*SIGN_IN_PATHS) and not session:
        return RedirectResponse("/login",303) if request.method=="GET" else error_page(request,401,"Sign in required")
    response=await finished_receipt(request,await call_next(request))
    # Deny a delayed response when revocation or a project switch happened during a read or remote receipt.
    if session and request.url.path not in ("/healthz","/login","/logout","/project") and response.status_code<400:
        if scope_changed(request):
            response=HTMLResponse('Session or project scope changed. <a href="/">Open the board</a>',403)
    add_security_headers(request,response)
    return response

async def policy_unavailable(request,call_next):
    # install() adds it after boundary, so it wraps it: a stored-policy fault anywhere refuses the request and says why.
    try:
        return await call_next(request)
    except PolicyError as error:
        return PlainTextResponse(str(error),status_code=503,headers={"Cache-Control":"no-store"})

def way_back(request):
    """The page the reader came from on this board, or the board's start page."""
    referer=urlsplit(request.headers.get("referer",""))
    back=referer.path+("?"+referer.query if referer.query else "")
    if f"{referer.scheme}://{referer.netloc}"!=request.app.state.board.origin or not back.startswith("/") or back.startswith("//"):
        return "/"
    return back

def error_page(request,status,message,headers=None):
    # A React page reads its data from /api routes and sends its forms with fetch, and shows the reason itself.
    if request.url.path.startswith("/api/") or request.headers.get("accept")=="application/json":
        return JSONResponse({"detail":message},status,headers)
    back=way_back(request)
    bare=html.escape(message)+' <a href="/">Open the board</a>'
    # A refusal or error keeps the board shell and offers a way back. As in the boundary check, a session
    # whose scope changed mid-request gets only the message; so does a fault while rendering the page.
    try:
        if getattr(request.state,"session",None) and scope_changed(request):
            response=HTMLResponse(bare)
        else:
            response=request.app.state.board.page(request,"Request not completed","error",message=message,back=back)
    except Exception:
        response=HTMLResponse(bare)
    response.status_code=status
    response.headers.update(headers or {})
    return response

async def held(request,exc): return error_page(request,409,"Held: "+str(exc))
async def conflict(request,exc): return error_page(request,409,str(exc))  # ledger refusals are fixed text naming what is wrong
async def invalid(request,exc): return error_page(request,400,str(exc))
async def denied(request,exc): return error_page(request,403,"Command authority expired.")
async def absent(request,exc): return error_page(request,404,"Record unavailable.")
async def busy(request,exc):
    # The autopilot held the database for longer than the wait. Nothing of this request was saved.
    if "locked" not in str(exc): raise exc
    return error_page(request,503,"The board is busy. Try again.")
async def refused(request,exc):
    # Browsers get a board page; API and test clients keep FastAPI's JSON body.
    if "text/html" not in request.headers.get("accept",""):
        return await http_exception_handler(request,exc)
    return error_page(request,exc.status_code,str(exc.detail),exc.headers)

def install(app):
    """Add the two middlewares and the answer of each refusal to the application."""
    app.middleware("http")(boundary)
    app.middleware("http")(policy_unavailable)
    for error,answer in ((Held,held),(LedgerConflict,conflict),(LedgerInvalid,invalid),(PermissionError,denied),
                         (LedgerNotFound,absent),(sqlite3.OperationalError,busy),(StarletteHTTPException,refused)):
        app.add_exception_handler(error,answer)
