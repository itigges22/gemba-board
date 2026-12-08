"""The data that the React pages read from the /api routes (docs/decisions/0001-board-pages-in-react.md).
ui/make_types.py writes ui/src/api.ts from these models, so the pages and the board use the same field names."""
from datetime import date
from typing import Literal

from pydantic import BaseModel


class Shell(BaseModel):
    """What the page shell shows on each React page: the reader, the project, the menu and the status line."""
    user: str
    role: str | None  # the reader's role in the project, as the page shows it, for example "Host operator"
    csrf: str
    project: str
    projects: list[str]
    theme: Literal["system", "light", "dark"]  # from Personal settings
    triage: int
    actions: int
    alerts: int | None  # the open alerts of the factory itself; None for a reader without the "operate" grant
    autopilot_on: bool  # the autopilot starts agents for this project
    working: int | None  # the agents that work now; None for a reader without the "operate" grant
    unprotected: int | None  # the records that the vault did not acknowledge yet; None without the "operate" grant
    unprotected_since: str | None
    can_operate: bool
    can_set_personal: bool
    update: bool  # a newer version of the board exists; False for a reader without the "operate" grant


class Department(BaseModel):
    role: str
    holds: int
    waiting: int
    slots: int | None  # the size now; None when the department has no size of its own: only the total limits it
    approved: int | None  # the size that the owner allowed; up to it the autopilot adds an agent by itself
    request: int | None  # the work item that asks the owner for one agent more or one agent less
    note: str  # the last change of the size that the autopilot made; "" when there is none
    noted_at: str


class Agent(BaseModel):
    """One autopilot session or one enrolled agent."""
    department: str
    name: str | None  # None for a reader without the "operate" grant
    identity: str | None  # the tool or provider, the account and the session; None without the "operate" grant
    state: str
    work_id: int | None  # the item that the agent works on now
    work_href: str | None
    stage: str | None


class UsageReading(BaseModel):
    tool: str
    window_minutes: int
    used_percent: float
    resets: str
    read: str
    current: bool  # False after the window reset
    limited: bool
    warning: bool


class Usage(BaseModel):
    ceiling: float
    warning: float
    readings: list[UsageReading]


class Tool(BaseModel):
    tool: str  # the name of the tool for people, for example "Claude Code"
    version: str  # "" when the tool is not installed
    status: str  # "Ready", "Not installed" or "Not signed in"
    last_update: str  # the result and the time of the last update that the board started; "" before the first one
    update_failed: bool  # the last update failed: the page tells that a person must update the tool
    next_step: str  # the step that a person must do before the tool can work; "" when none is open


class Alert(BaseModel):
    text: str
    opened: str
    closed: str | None  # None while the fault is there
    notice: str  # how the ping to the owner's phone stands, for example "Sent to ntfy"
    qa_state: str | None  # whether the factory QA lead took it, for example "Picked up"; None for the lead's own alerts
    qa_doing: str | None  # what the lead does to repair it, in the lead's words, with the time it said so


class QaNow(BaseModel):
    state: str  # from the lead's screen: "Working now", "Waiting for a message" or "Not running"
    since: str | None  # the time of the lead's last screen change
    report: str | None  # the summary of the lead's latest report, in its words, with the time it wrote it


class QaWait(BaseModel):
    at: str  # when the lead reported it
    work_id: int
    wait: str  # what the item waits for, in the lead's words
    action: str  # what the lead did, and what the board did when the lead ended the wait


class Alerts(BaseModel):
    """The alerts of the factory itself (factory_alerts.py), the open ones first, and what the factory QA lead does."""
    qa_now: QaNow
    alerts: list[Alert]
    waits: list[QaWait]  # the newest waits that the lead checked, the newest first


class SessionRow(BaseModel):
    """One work session on the Agents page."""
    work_id: int
    name: str  # the name of the session on the agent host
    stage: str  # plan, build or review
    tool: str
    model: str  # the model and the effort that the board chose, or the words that the tool runs its usual model
    state: str  # for example "Working" or "Needs you · no answer", with the reason when one exists
    open: bool  # False when the session stopped or closed
    started: str
    changed: str  # the time of the last state change


class BackgroundAgent(BaseModel):
    name: str
    state: str
    last_activity: str | None  # None when the agent did not act yet
    detail: str | None
    link: str | None  # where the reader starts the agent or sees its work
    link_text: str | None


class Job(BaseModel):
    name: str
    every: str  # the time between two starts, for example "5 min"
    last_run: str | None  # None when the job did not run yet
    result: str | None  # "ok", or the failure of the last run


class Agents(BaseModel):
    """Each agent of the board: the work sessions, the background agents and the scheduled jobs (agents_page.py)."""
    sessions: list[SessionRow]  # the newest first
    background: list[BackgroundAgent]
    jobs: list[Job]


class Departments(BaseModel):
    departments: list[Department]
    agents: list[Agent]
    usage: Usage | None  # None for a reader without the "operate" grant, and when no reading exists
    tools: list[Tool]  # empty for a reader without the "operate" grant, and before the agent host's first report
    autopilot_on: bool
    total: int  # how many agents of all departments work at one time
    can_change: bool  # the reader may change the size of a department
    csrf: str
    key: str


# ---- Measures, the area "Factory flow". "Review" is the reviewed typical range of the waits (the flow baseline). ----

class ChartPoint(BaseModel):
    when: str  # the time of the first claim, in the reader's time zone
    value: float
    mark: Literal["usual", "unusual", "change"]  # "change": the normal range changed at this point
    note: str  # the work item
    href: str | None  # the page of a recorded unusual wait, or the place on this page to record it


class ChartRange(BaseModel):
    """The typical range of the chart points from position `first` to position `last`."""
    first: int
    last: int
    lower: float | None  # None: no lower limit
    centre: float | None  # None: no reviewed range for these points
    upper: float | None
    outside: int  # the number of these points outside the range


class WaitingWork(BaseModel):
    id: int
    title: str
    state: str
    age: float | None  # minutes


class AgentSession(BaseModel):
    work_id: int
    merged: list[str]  # the addresses of the merged pull requests of the item
    step: str
    state: str
    report_status: str | None
    report: str | None  # the start of the latest report


class FormField(BaseModel):
    name: str
    value: str


class Undo(BaseModel):
    """The form that sets a setting back to its value before the reader changed it."""
    route: str
    fields: list[FormField]
    before: str


class HealthLine(BaseModel):
    """One check of the factory: green when ok."""
    ok: bool
    text: str
    href: str | None


class Flow(BaseModel):
    health_status: str  # the one sentence that answers "is the factory moving, and is anything stuck?"
    health_tone: Literal["good", "bad"]
    health: list[HealthLine]
    # The models of these fields come later in this file.
    numbers: list["BigNumber"]  # the last 7 days against the 7 days before
    control: list["TitledChart"]  # the control charts of the factory process
    in_out: "Records"  # the work that arrived and left in each week
    stages: "BarChart"  # where the time goes
    queue: list[WaitingWork]
    sessions: list[AgentSession]
    qa_summary: "QaSummary | None"  # the newest daily summary of the factory QA lead


class QaSummary(BaseModel):
    """The factory QA lead's summary of one day, for the owner (factory_qa.py)."""
    day: str  # YYYY-MM-DD, UTC
    text: str


class Working(BaseModel):
    """One agent that works now."""
    work_id: int
    title: str
    doing: str  # "planning", "building", "reviewing" or "testing on the graphics card"
    tool: str | None  # None for a reader without the "operate" grant
    working_for: str  # the time since the agent or its test on the card started, for example "12 min"


class Decision(BaseModel):
    """One open action that waits for the reader."""
    body: str
    work_id: int
    title: str
    due: str | None
    overdue: bool
    waiting: str


class Finished(BaseModel):
    """One report of an agent, or one merged pull request."""
    work_id: int
    title: str
    doing: str  # "planning", "building", "reviewing" or "merged"
    at: str
    note: str | None
    url: str | None  # the pull request, for a merge


class Queued(BaseModel):
    work_id: int
    title: str
    doing: str


class Stage(BaseModel):
    """One stage of the product direction (direction.py)."""
    name: str
    text: str
    state: Literal["done", "now", "later"]
    issues: list[str]  # links to the GitHub issues that define the stage


class Attention(BaseModel):
    mark: str
    text: str


class Saved(BaseModel):
    """The receipt of the reader's last save: the item, its state now and the next step."""
    work_id: int
    title: str
    state: str
    next_step: str
    result: str | None  # for a save that recorded the result of an action: the action and its state now
    undo: Undo | None  # the form that moves the item back to its state before a triage decision; `before` is that state
    no_undo: bool  # True when the triage decision changed more than the state, so the board cannot undo it


class Capture(BaseModel):
    """What the "Add work" form sends with each post."""
    csrf: str
    key: str


class FloorDepartment(BaseModel):
    role: str
    active: int
    slots: int
    backlog: list[int]


class NextAction(BaseModel):
    body: str
    owner: str
    due: str | None
    overdue: bool
    resume_when: str | None


class OpenWork(BaseModel):
    id: int
    title: str
    kind: str
    state: str
    owner: str | None
    changed: str
    next: NextAction | None  # the newest open action on the item
    upstream: str | None  # for an item from a GitHub issue or pull request: its source and public ID
    upstream_href: str | None


class Floor(BaseModel):
    autopilot_on: bool
    working: list[Working]
    decisions: list[Decision]
    finished_day: int  # the reports and merged pull requests of the last 24 hours
    finished: list[Finished]  # the newest 5
    next: list[Queued]
    deferred: int
    stages: list[Stage]
    attention: list[Attention]
    saved: Saved | None  # only after a save that returns the reader to this page
    capture: Capture | None  # None for a reader who cannot add work
    departments: list[str]
    department: str  # the department filter; "" shows all
    mine: bool
    floor: list[FloorDepartment]
    work: list[OpenWork]


class FactoryMessage(BaseModel):
    """One message of "Talk to the factory"."""
    id: int
    role: Literal["owner", "lead"]
    body: str
    html: str | None  # the lead's answer as HTML that chat_format.py made safe; None for the owner's message
    thinking: str
    created_at: str


class FactoryTalk(BaseModel):
    messages: list[FactoryMessage]
    csrf: str  # each command that the page sends carries it
    can_send: bool  # False for a reader who can read the conversation only


class RoadmapRow(BaseModel):
    """One request on the roadmap. Only a request with dates has a bar: x, width and dates."""
    id: int
    title: str
    version: int  # the count of date changes; the board refuses a save that names an old count
    agent: str | None  # what an agent does on the request now, or its place in the autopilot's queue
    start: date | None
    target: date | None
    x: int | None = None
    width: int | None = None
    dates: str | None = None  # for example "9 Nov 2026 to 22 Nov 2026"
    planned_start: date | None  # the first days that the request got; `start` and `target` are the days planned now
    planned_target: date | None
    actual_start: date | None  # the day that the first agent session started
    actual_end: date | None  # the day that the request was completed


class RoadmapGroup(BaseModel):
    state: str
    name: str
    tone: Literal["waiting", "blocked", "ok", "accent", "neutral"]  # the meaning of the bar colour
    rows: list[RoadmapRow]


class RoadmapMark(BaseModel):
    x: float
    label: str


class RoadmapShade(BaseModel):
    x: float
    width: float


class Roadmap(BaseModel):
    """The roadmap chart (roadmap.py). Each x and width is in pixels from the first day of the time scale."""
    board: Literal["product", "gemba"]  # the product's requests, or the Gemba process improvements
    zoom: Literal["month", "quarter", "year"]
    q: str
    done: bool  # True when the chart shows the completed requests too
    can_plan: bool  # True for a reader who can set dates
    csrf: str
    day: int  # the width of one day
    first: date
    last: date
    width: int
    groups: list[RoadmapGroup]
    spans: list[RoadmapMark]  # the top row of the time scale: months, or years at the year zoom
    ticks: list[RoadmapMark]  # the bottom row: days, weeks or months
    shades: list[RoadmapShade]  # weekends, or each second month at the year zoom
    lines: list[float]  # the start of each month
    today_x: float
    today_label: str
    estimated_end: date | None  # the last target day of the open requests that have days


# ---- The work item page. work_item.py makes the forms and the facts. ----

class ItemChoice(BaseModel):
    value: str
    label: str


class ItemField(BaseModel):
    name: str
    label: str
    # "password" is the reader's own password. "new_password" is a password that the reader makes for an account.
    # "secret" is a key that the board sends on and does not keep: the browser hides it and does not offer to save it.
    kind: Literal["text", "long", "number", "time", "choice", "check", "hidden", "password", "new_password", "secret"]
    value: str = ""  # the start value; for "check", the value that the board gets when the reader sets the box
    required: bool = False
    min: int = 1  # for "number": the smallest number that the browser accepts
    on: bool = False  # for "check": the box starts set
    options: list[ItemChoice] = []  # for "choice"


class ItemButton(BaseModel):
    label: str
    name: str = ""  # a form with two buttons sends the name and the value of the button that the reader used
    value: str = ""


class ItemForm(BaseModel):
    title: str
    action: str  # the route that the form sends to
    fields: list[ItemField]
    buttons: list[ItemButton]
    help: str | None  # the section of the Help page about the form


class ItemAction(BaseModel):
    """One open action on the item."""
    body: str
    owner: str
    yours: bool  # the factory waits for the reader
    due: str | None
    overdue: bool
    note: str | None
    forms: list[ItemForm]  # what the reader can do to close the action


class ItemAgent(BaseModel):
    """The newest agent session of the item."""
    doing: str  # "planning", "building" or "reviewing"
    # "reply_waits": the owner answered, and the reply waits for a free agent slot.
    state: Literal["working", "needs_you", "reply_waits", "finished", "stopped", "closed"]
    working_for: str  # the time since the agent started, for example "12 min"
    reason: str | None
    report: str | None  # the first part of the latest report
    report_more: str | None  # the remaining parts
    forms: list[ItemForm]  # reply and accept; empty for a reader who cannot send them


class ItemMessage(BaseModel):
    speaker: str
    relayed_by: str | None
    private: bool
    when: str
    body: str


class ItemEvent(BaseModel):
    """One line of the history of the item."""
    text: str
    linked: int | None  # the other item that the event names
    who: str
    when: str


class ItemFact(BaseModel):
    label: str
    text: str
    href: str | None
    block: bool  # a long text that keeps its line ends


class ItemFacts(BaseModel):
    title: str
    rows: list[ItemFact]


class ItemSaved(BaseModel):
    """The receipt of the reader's last save. The saved item can be a different item from the page's item."""
    work_id: int
    title: str
    text: str
    undo: ItemForm | None


class WorkItem(BaseModel):
    id: int
    title: str
    kind: str
    detail: str
    where: str  # the state in everyday words
    stage: int | None  # for a request: 0 New, 1 Plan, 2 Queue, 3 Work, 4 Done
    csrf: str
    saved: ItemSaved | None
    decide: ItemForm | None  # the decision on a new item, for a reader who can make it
    actions: list[ItemAction]  # the open actions
    agent: ItemAgent | None
    messages: list[ItemMessage]
    message_form: ItemForm | None  # None for a reader who cannot post a message
    history: list[ItemEvent]  # the newest first
    forms: list[ItemForm]  # the forms that an owner uses seldom
    facts: list[ItemFacts]


class MyAction(BaseModel):
    """One open action of the reader on My actions, with what the reader does to close it."""
    id: int
    version: int  # the board refuses a result that names an old version
    work_id: int
    title: str  # the title of the item
    body: str
    # "decide": approve or decline a proposal. "answer": reply to the agent. "done": mark it done. "report": mark it
    # done and write what you did. "form": the item page has the form, or the reader cannot close this action.
    do: Literal["decide", "answer", "done", "report", "form"]
    work_version: int | None  # the version of the item, for "decide"
    backup_for: str | None  # the owner, when the action is offered to the reader as a backup
    due: str | None
    overdue: bool
    waiting: str
    resume_when: str | None  # the condition that completes the action
    evidence: str | None
    notice: str | None  # where the notice to the reader stands


class UpstreamIssue(BaseModel):
    number: int
    title: str
    href: str


class Inventory(BaseModel):
    """GitHub issues that are Ready and that nobody took. The list does not assign work."""
    title: str
    status: str
    issues: list[UpstreamIssue]


class WorkList(BaseModel):
    """The views "My actions", "Completed" and "New requests" of the Work page."""
    view: Literal["actions", "completed", "triage"]
    csrf: str
    key: str  # each form on the page sends this key with its own ending, so the board records a double post one time
    can_add: bool  # the reader can add work
    saved: Saved | None
    actions: list[MyAction]  # only on My actions
    work: list[OpenWork]
    inventories: list[Inventory]  # only on New requests


class HelpPlace(BaseModel):
    """A place in a help topic that a link can open: a form section or a heading."""
    id: str
    title: str


class HelpTopic(BaseModel):
    id: str
    title: str
    html: str  # the text of the topic from templates/help.html. It is the board's own text and holds no data of a user.
    sections: list[HelpPlace]


class HelpGroup(BaseModel):
    title: str
    topics: list[HelpTopic]


class Help(BaseModel):
    """The Help page: each group of the topic list and its topics."""
    groups: list[HelpGroup]


class HelpAnswer(BaseModel):
    """A form section of Help that matches a question."""
    id: str
    title: str
    summary: str


class HelpAnswers(BaseModel):
    answers: list[HelpAnswer]  # the best match first; empty when no word of the question matches


# ---- The Settings page (/operations). operations_page.py makes the parts and the forms. ----

class OperationsTable(BaseModel):
    title: str  # a table with a title is a record, which the page shows after a click
    head: list[str]
    rows: list[list[str]]
    empty: str  # the line that the page shows when the table has no rows


class OperationsLink(BaseModel):
    label: str
    href: str


class OperationsPart(BaseModel):
    """One part of a group of the page. Other pages link to it with its id, as in /operations#settings-departments."""
    id: str
    title: str
    now: str  # what is in force, in a few words; the page shows it beside the title
    group: str  # the group of the page that shows this part
    notes: list[str]
    links: list[OperationsLink]  # the pages that hold the rest of this subject
    # Each setting: its name, present value, default, end time, last change, and who can change it.
    settings: list[list[str]]
    tables: list[OperationsTable]
    forms: list[ItemForm]  # only the forms that the reader may use


class Operations(BaseModel):
    csrf: str
    saved: str | None  # what the reader saved immediately before this page
    undo: ItemForm | None  # the form that sets that setting back to its value before the save
    autopilot_on: bool
    agents_limit: int  # how many agents the autopilot may have at work at one time
    agents_working: int
    repository: str  # where the agents build, as GitHub names it; "" for a project with no repository
    work_branch: str  # the branch of the repository that each pull request goes to
    autopilot_forms: list[ItemForm]  # empty for a reader who cannot change the autopilot
    parts: list[OperationsPart]


class QualityTile(BaseModel):
    """One large number at the top of Quality checks."""
    label: str
    value: str  # "Unknown" when the board has no reading
    note: str
    tone: Literal["good", "bad", "neutral"]


class TitledChart(BaseModel):
    title: str
    unit: str
    points: list[ChartPoint]
    ranges: list[ChartRange]
    since: str | None = None  # the start of the current normal range of a control chart


class ShareBar(BaseModel):
    name: str
    value: float | None  # None: not measured
    share: float | None  # the part of the total, from 0 to 1; None when the total is not complete


class Records(BaseModel):
    """One table behind a click."""
    title: str
    line: str | None
    head: list[str]
    rows: list[list[str]]


class FileRanking(BaseModel):
    """The complexity of each folder and file, the largest first."""
    metric: str  # "cognitive" or "cyclomatic"
    folder: str  # the folder that the rows are in; empty for the top
    search: str
    line: str
    rows: list[ShareBar]  # the name of a folder ends with "/"


class Quality(BaseModel):
    status: str  # the one sentence that answers "is quality good?"
    tone: Literal["good", "bad", "neutral"]
    warnings: list[str]  # the data that is old or closed to this reader
    tiles: list[QualityTile]  # empty with no quality data
    numbers: list["BigNumber"]  # the review and delivery measures against the time before
    process: list[TitledChart]  # the control charts of the review and delivery measures
    charts: list[TitledChart]  # the open and new code problems
    hardest: "BarChart"  # the files that are hardest to change
    families: list[ShareBar]  # the rules that found the newest problems
    records: list[Records]
    files: FileRanking | None


# ---- Measures, the area "Usage". measure_pages.py makes these answers. ----

Tone = Literal["good", "warning", "bad", "plain"]


class Series(BaseModel):
    """One value over time, for a run chart."""
    title: str
    unit: str
    points: list[ChartPoint]  # the oldest first
    empty: str  # what the page tells when there is no point


class Bar(BaseModel):
    name: str
    value: float
    text: str  # the value in words, at the end of the bar
    href: str | None
    tone: Literal["plain", "warning", "danger"]


class BarChart(BaseModel):
    """A comparison as plain bars."""
    title: str
    full: float | None  # the value of a full bar; None: the largest value
    bars: list[Bar]
    empty: str  # what the page tells when there is no bar


class BigNumber(BaseModel):
    label: str
    value: str
    change: str  # the value against the time before, in words; "" when it is not known
    tone: Tone  # the colour of `change`


class UsageMeasures(BaseModel):
    headline: str
    tone: Tone
    detail: str
    numbers: list[BigNumber]
    charts: list[Series]
    bars: list[BarChart]


# ---- Improvements and its records, Search and Personal settings ----

class ImprovementRow(BaseModel):
    """One process improvement that an agent proposed (improvement.py)."""
    id: int
    title: str  # the title without "Improvement: "
    state: str
    measure: str  # the measure that the change must make better, or "No measure named"
    # Better, Worse, No clear change, "Measuring (n of 20)", Not enough history or Not delivered yet
    result: str
    charts: list[TitledChart]  # the measure, then lead time (the guard), before and after the change


class WaitingProposal(BaseModel):
    id: int
    title: str


class Improvements(BaseModel):
    rows: list[ImprovementRow]  # the newest first
    waiting: list[WaitingProposal]  # the proposals that wait for the reader's approval in My actions
    sessions: list[AgentSession]


class Search(BaseModel):
    q: str
    work: list[OpenWork]


class Passkey(BaseModel):
    label: str  # the name that the reader gave it
    added: str
    remove: ItemForm


class PersonalSettings(BaseModel):
    csrf: str
    form: ItemForm
    changed: str | None  # when the reader last changed a choice
    saved: str | None  # what the reader saved immediately before this page
    passkeys: list[Passkey]
    user: str  # the account name, which the device shows for a new passkey
    passkey_user: str  # the identifier that the device stores for the account
    undo: ItemForm | None  # puts back the choices that the save replaced


class CodeCopy(BaseModel):
    """One copy of the repository on the agent machine."""
    name: str  # "github" for the copy of the work branch on GitHub, or the name of an agent session, such as gf-12
    commit: str
    ahead: int  # the commits that the work branch on GitHub does not have
    changed: int  # the files with a change that no commit holds


class CodeCommit(BaseModel):
    id: str
    parents: list[str]  # the commits before this one; a merge has two
    refs: list[str]  # the branches that point at this commit, and "HEAD" for the commit of the copy
    author: str
    date: str
    subject: str
    local: bool  # no branch on GitHub has this commit


class CodeFile(BaseModel):
    text: str
    before: str  # the text to compare with: the file on the work branch on GitHub, or in the commit before
    kind: str  # how the page shows the file: "text", "image", "pdf" or "document" (file_views.py)
    html: str | None  # a Markdown file, a Word document or a slide deck as safe HTML
    binary: bool
    too_large: bool


class Code(BaseModel):
    """The Code page: the copies of the project, the files of one copy and one file."""
    repository: str
    branch: str
    copies: list[CodeCopy]
    shown: str  # the name of the copy that the page shows
    commits: list[CodeCommit]  # the newest commits of this copy, the newest first
    commit: str  # the commit whose changes the page shows, "" for the files as they are now
    files: list[str]  # the files of the copy, or the files that the commit changed
    changed: list[str]  # the files of this copy that differ from the work branch on GitHub
    path: str
    file: CodeFile | None
    error: str | None
    csrf: str


class Plan(BaseModel):
    id: int  # the work item that the upload made
    title: str
    state: str  # the state of the item, as the page shows it, for example "Needs triage"
    created_at: str


class Plans(BaseModel):
    plans: list[Plan]
    csrf: str
    key: str
