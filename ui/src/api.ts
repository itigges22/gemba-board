// make_types.py made this file from page_api.py. Do not edit it.

export type Shell = {
  user: string;
  role: string | null;
  csrf: string;
  project: string;
  projects: string[];
  theme: "system" | "light" | "dark";
  triage: number;
  actions: number;
  alerts: number | null;
  autopilot_on: boolean;
  working: number | null;
  unprotected: number | null;
  unprotected_since: string | null;
  can_operate: boolean;
  can_set_personal: boolean;
  update: boolean;
};

export type Department = {
  role: string;
  holds: number;
  waiting: number;
  slots: number | null;
  approved: number | null;
  request: number | null;
  note: string;
  noted_at: string;
};

export type Agent = {
  department: string;
  name: string | null;
  identity: string | null;
  state: string;
  work_id: number | null;
  work_href: string | null;
  stage: string | null;
};

export type UsageReading = {
  tool: string;
  window_minutes: number;
  used_percent: number;
  resets: string;
  read: string;
  current: boolean;
  limited: boolean;
  warning: boolean;
};

export type Usage = {
  ceiling: number;
  warning: number;
  readings: UsageReading[];
};

export type Tool = {
  tool: string;
  version: string;
  status: string;
  last_update: string;
  update_failed: boolean;
  next_step: string;
};

export type Alert = {
  text: string;
  opened: string;
  closed: string | null;
  notice: string;
  qa_state: string | null;
  qa_doing: string | null;
};

export type QaNow = {
  state: string;
  since: string | null;
  report: string | null;
};

export type QaWait = {
  at: string;
  work_id: number;
  wait: string;
  action: string;
};

export type Alerts = {
  qa_now: QaNow;
  alerts: Alert[];
  waits: QaWait[];
};

export type SessionRow = {
  work_id: number;
  name: string;
  stage: string;
  tool: string;
  model: string;
  state: string;
  open: boolean;
  started: string;
  changed: string;
};

export type BackgroundAgent = {
  name: string;
  state: string;
  last_activity: string | null;
  detail: string | null;
  link: string | null;
  link_text: string | null;
};

export type Job = {
  name: string;
  every: string;
  last_run: string | null;
  result: string | null;
};

export type Agents = {
  sessions: SessionRow[];
  background: BackgroundAgent[];
  jobs: Job[];
};

export type Departments = {
  departments: Department[];
  agents: Agent[];
  usage: Usage | null;
  tools: Tool[];
  autopilot_on: boolean;
  total: number;
  can_change: boolean;
  csrf: string;
  key: string;
};

export type ChartPoint = {
  when: string;
  value: number;
  mark: "usual" | "unusual" | "change";
  note: string;
  href: string | null;
};

export type ChartRange = {
  first: number;
  last: number;
  lower: number | null;
  centre: number | null;
  upper: number | null;
  outside: number;
};

export type WaitingWork = {
  id: number;
  title: string;
  state: string;
  age: number | null;
};

export type AgentSession = {
  work_id: number;
  merged: string[];
  step: string;
  state: string;
  report_status: string | null;
  report: string | null;
};

export type FormField = {
  name: string;
  value: string;
};

export type Undo = {
  route: string;
  fields: FormField[];
  before: string;
};

export type HealthLine = {
  ok: boolean;
  text: string;
  href: string | null;
};

export type Flow = {
  health_status: string;
  health_tone: "good" | "bad";
  health: HealthLine[];
  numbers: BigNumber[];
  control: TitledChart[];
  in_out: Records;
  stages: BarChart;
  queue: WaitingWork[];
  sessions: AgentSession[];
  qa_summary: QaSummary | null;
};

export type QaSummary = {
  day: string;
  text: string;
};

export type Working = {
  work_id: number;
  title: string;
  doing: string;
  tool: string | null;
  working_for: string;
};

export type Decision = {
  body: string;
  work_id: number;
  title: string;
  due: string | null;
  overdue: boolean;
  waiting: string;
};

export type Finished = {
  work_id: number;
  title: string;
  doing: string;
  at: string;
  note: string | null;
  url: string | null;
};

export type Queued = {
  work_id: number;
  title: string;
  doing: string;
};

export type Stage = {
  name: string;
  text: string;
  state: "done" | "now" | "later";
  issues: string[];
};

export type Attention = {
  mark: string;
  text: string;
};

export type Saved = {
  work_id: number;
  title: string;
  state: string;
  next_step: string;
  result: string | null;
  undo: Undo | null;
  no_undo: boolean;
};

export type Capture = {
  csrf: string;
  key: string;
};

export type FloorDepartment = {
  role: string;
  active: number;
  slots: number;
  backlog: number[];
};

export type NextAction = {
  body: string;
  owner: string;
  due: string | null;
  overdue: boolean;
  resume_when: string | null;
};

export type OpenWork = {
  id: number;
  title: string;
  kind: string;
  state: string;
  owner: string | null;
  changed: string;
  next: NextAction | null;
  upstream: string | null;
  upstream_href: string | null;
};

export type Floor = {
  autopilot_on: boolean;
  working: Working[];
  decisions: Decision[];
  finished_day: number;
  finished: Finished[];
  next: Queued[];
  deferred: number;
  stages: Stage[];
  attention: Attention[];
  saved: Saved | null;
  capture: Capture | null;
  departments: string[];
  department: string;
  mine: boolean;
  floor: FloorDepartment[];
  work: OpenWork[];
};

export type FactoryMessage = {
  id: number;
  role: "owner" | "lead";
  body: string;
  html: string | null;
  thinking: string;
  created_at: string;
};

export type FactoryTalk = {
  messages: FactoryMessage[];
  csrf: string;
  can_send: boolean;
};

export type RoadmapRow = {
  id: number;
  title: string;
  version: number;
  agent: string | null;
  start: string | null;
  target: string | null;
  x: number | null;
  width: number | null;
  dates: string | null;
  planned_start: string | null;
  planned_target: string | null;
  actual_start: string | null;
  actual_end: string | null;
};

export type RoadmapGroup = {
  state: string;
  name: string;
  tone: "waiting" | "blocked" | "ok" | "accent" | "neutral";
  rows: RoadmapRow[];
};

export type RoadmapMark = {
  x: number;
  label: string;
};

export type RoadmapShade = {
  x: number;
  width: number;
};

export type Roadmap = {
  board: "product" | "gemba";
  zoom: "month" | "quarter" | "year";
  q: string;
  done: boolean;
  can_plan: boolean;
  csrf: string;
  day: number;
  first: string;
  last: string;
  width: number;
  groups: RoadmapGroup[];
  spans: RoadmapMark[];
  ticks: RoadmapMark[];
  shades: RoadmapShade[];
  lines: number[];
  today_x: number;
  today_label: string;
  estimated_end: string | null;
};

export type ItemChoice = {
  value: string;
  label: string;
};

export type ItemField = {
  name: string;
  label: string;
  kind: "text" | "long" | "number" | "time" | "choice" | "check" | "hidden" | "password" | "new_password" | "secret";
  value: string;
  required: boolean;
  min: number;
  on: boolean;
  options: ItemChoice[];
};

export type ItemButton = {
  label: string;
  name: string;
  value: string;
};

export type ItemForm = {
  title: string;
  action: string;
  fields: ItemField[];
  buttons: ItemButton[];
  help: string | null;
};

export type ItemAction = {
  body: string;
  owner: string;
  yours: boolean;
  due: string | null;
  overdue: boolean;
  note: string | null;
  forms: ItemForm[];
};

export type ItemAgent = {
  doing: string;
  state: "working" | "needs_you" | "reply_waits" | "finished" | "stopped" | "closed";
  working_for: string;
  reason: string | null;
  report: string | null;
  report_more: string | null;
  forms: ItemForm[];
};

export type ItemMessage = {
  speaker: string;
  relayed_by: string | null;
  private: boolean;
  when: string;
  body: string;
};

export type ItemEvent = {
  text: string;
  linked: number | null;
  who: string;
  when: string;
};

export type ItemFact = {
  label: string;
  text: string;
  href: string | null;
  block: boolean;
};

export type ItemFacts = {
  title: string;
  rows: ItemFact[];
};

export type ItemSaved = {
  work_id: number;
  title: string;
  text: string;
  undo: ItemForm | null;
};

export type WorkItem = {
  id: number;
  title: string;
  kind: string;
  detail: string;
  where: string;
  stage: number | null;
  csrf: string;
  saved: ItemSaved | null;
  decide: ItemForm | null;
  actions: ItemAction[];
  agent: ItemAgent | null;
  messages: ItemMessage[];
  message_form: ItemForm | null;
  history: ItemEvent[];
  forms: ItemForm[];
  facts: ItemFacts[];
};

export type MyAction = {
  id: number;
  version: number;
  work_id: number;
  title: string;
  body: string;
  do: "decide" | "answer" | "done" | "report" | "form";
  work_version: number | null;
  backup_for: string | null;
  due: string | null;
  overdue: boolean;
  waiting: string;
  resume_when: string | null;
  evidence: string | null;
  notice: string | null;
};

export type UpstreamIssue = {
  number: number;
  title: string;
  href: string;
};

export type Inventory = {
  title: string;
  status: string;
  issues: UpstreamIssue[];
};

export type WorkList = {
  view: "actions" | "completed" | "triage";
  csrf: string;
  key: string;
  can_add: boolean;
  saved: Saved | null;
  actions: MyAction[];
  work: OpenWork[];
  inventories: Inventory[];
};

export type HelpPlace = {
  id: string;
  title: string;
};

export type HelpTopic = {
  id: string;
  title: string;
  html: string;
  sections: HelpPlace[];
};

export type HelpGroup = {
  title: string;
  topics: HelpTopic[];
};

export type Help = {
  groups: HelpGroup[];
};

export type HelpAnswer = {
  id: string;
  title: string;
  summary: string;
};

export type HelpAnswers = {
  answers: HelpAnswer[];
};

export type OperationsTable = {
  title: string;
  head: string[];
  rows: string[][];
  empty: string;
};

export type OperationsLink = {
  label: string;
  href: string;
};

export type OperationsPart = {
  id: string;
  title: string;
  now: string;
  group: string;
  notes: string[];
  links: OperationsLink[];
  settings: string[][];
  tables: OperationsTable[];
  forms: ItemForm[];
};

export type Operations = {
  csrf: string;
  saved: string | null;
  undo: ItemForm | null;
  autopilot_on: boolean;
  agents_limit: number;
  agents_working: number;
  repository: string;
  work_branch: string;
  autopilot_forms: ItemForm[];
  parts: OperationsPart[];
};

export type QualityTile = {
  label: string;
  value: string;
  note: string;
  tone: "good" | "bad" | "neutral";
};

export type TitledChart = {
  title: string;
  unit: string;
  points: ChartPoint[];
  ranges: ChartRange[];
  since: string | null;
};

export type ShareBar = {
  name: string;
  value: number | null;
  share: number | null;
};

export type Records = {
  title: string;
  line: string | null;
  head: string[];
  rows: string[][];
};

export type FileRanking = {
  metric: string;
  folder: string;
  search: string;
  line: string;
  rows: ShareBar[];
};

export type Quality = {
  status: string;
  tone: "good" | "bad" | "neutral";
  warnings: string[];
  tiles: QualityTile[];
  numbers: BigNumber[];
  process: TitledChart[];
  charts: TitledChart[];
  hardest: BarChart;
  families: ShareBar[];
  records: Records[];
  files: FileRanking | null;
};

export type Series = {
  title: string;
  unit: string;
  points: ChartPoint[];
  empty: string;
};

export type Bar = {
  name: string;
  value: number;
  text: string;
  href: string | null;
  tone: "plain" | "warning" | "danger";
};

export type BarChart = {
  title: string;
  full: number | null;
  bars: Bar[];
  empty: string;
};

export type BigNumber = {
  label: string;
  value: string;
  change: string;
  tone: "good" | "warning" | "bad" | "plain";
};

export type UsageMeasures = {
  headline: string;
  tone: "good" | "warning" | "bad" | "plain";
  detail: string;
  numbers: BigNumber[];
  charts: Series[];
  bars: BarChart[];
};

export type ImprovementRow = {
  id: number;
  title: string;
  state: string;
  measure: string;
  result: string;
  charts: TitledChart[];
};

export type WaitingProposal = {
  id: number;
  title: string;
};

export type Improvements = {
  rows: ImprovementRow[];
  waiting: WaitingProposal[];
  sessions: AgentSession[];
};

export type Search = {
  q: string;
  work: OpenWork[];
};

export type Passkey = {
  label: string;
  added: string;
  remove: ItemForm;
};

export type PersonalSettings = {
  csrf: string;
  form: ItemForm;
  changed: string | null;
  saved: string | null;
  passkeys: Passkey[];
  user: string;
  passkey_user: string;
  undo: ItemForm | null;
};

export type CodeCopy = {
  name: string;
  commit: string;
  ahead: number;
  changed: number;
};

export type CodeCommit = {
  id: string;
  parents: string[];
  refs: string[];
  author: string;
  date: string;
  subject: string;
  local: boolean;
};

export type CodeFile = {
  text: string;
  before: string;
  kind: string;
  html: string | null;
  binary: boolean;
  too_large: boolean;
};

export type Code = {
  repository: string;
  branch: string;
  copies: CodeCopy[];
  shown: string;
  commits: CodeCommit[];
  commit: string;
  files: string[];
  changed: string[];
  path: string;
  file: CodeFile | null;
  error: string | null;
  csrf: string;
};

export type Plan = {
  id: number;
  title: string;
  state: string;
  created_at: string;
};

export type Plans = {
  plans: Plan[];
  csrf: string;
  key: string;
};

// The name of each state of a work item, from work_item.STATE_WORDS.
export const stateNames: { [state: string]: string } = {
  "needs_triage": "New request",
  "todo": "Open",
  "discovery": "Needs a look first",
  "ready": "Ready",
  "active": "In work",
  "blocked": "Stopped",
  "backlog": "Waiting",
  "parked": "On hold",
  "deferred": "Later",
  "done": "Completed",
  "declined": "Declined",
  "duplicate": "Duplicate"
};
