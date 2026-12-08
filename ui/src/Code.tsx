// The Code page: the files of the project's repository on the machine that runs the agents.
// GET /api/code gives the data (project_routes.py, api_code). The page shows one copy of the repository: the copy
// of the work branch as it is on GitHub, or the local worktree of one agent session. On the left is the tree of the
// files, or the history: the commits of the copy, each with the files that it changed. On the right is the editor
// of one file (Editor.tsx). For a file of a commit, the editor shows what the commit changed in it.
import { lazy, Suspense, useEffect, useRef, useState } from "react";
import type { MouseEvent, MutableRefObject } from "react";
import Button from "@atlaskit/button/new";
import Lozenge from "@atlaskit/lozenge";
import SectionMessage from "@atlaskit/section-message";
import Textfield from "@atlaskit/textfield";
import { Inline, Text } from "@atlaskit/primitives/compiled";
import { token } from "@atlaskit/tokens";
import type * as api from "./api";
import { graphRows } from "./commitGraph";
import type { GraphRow } from "./commitGraph";

// The editor is a large script. It loads only when the Code page shows a file.
const Editor = lazy(() => import("./Editor"));

const address = (copy: string, path = "", commit = "") =>
  `/code?copy=${encodeURIComponent(copy)}${commit ? `&commit=${commit}` : ""}${path ? `&path=${encodeURIComponent(path)}` : ""}`;
const border = `1px solid ${token("color.border")}`;
const MOST_FOUND = 200; // the search shows this number of files at most

// Sends one form to the board. Returns the answer, or the text of the problem in `problem`.
async function send(path: string, fields: Record<string, string>) {
  const response = await fetch(path, { method: "POST", headers: { accept: "application/json" }, body: new URLSearchParams(fields) });
  const answer = await response.json().catch(() => null);
  return response.ok ? { ...answer, problem: "" } : { problem: answer?.detail ?? `The board answered ${response.status}.` };
}

const command = async (path: string, csrf: string, fields: Record<string, string> = {}) =>
  (await send(path, { csrf, key: crypto.randomUUID(), ...fields })).problem as string;

// What a copy holds that GitHub does not have, in words.
function difference(copy: api.CodeCopy) {
  if (copy.ahead === 0 && copy.changed === 0) return "the same as GitHub";
  const parts = [];
  if (copy.ahead) parts.push(`${copy.ahead} commit${copy.ahead === 1 ? "" : "s"}`);
  if (copy.changed) parts.push(`${copy.changed} changed file${copy.changed === 1 ? "" : "s"}`);
  return `${parts.join(" and ")} not on GitHub`;
}

// Each folder above the file, for example "docs/" and "docs/guides/" for "docs/guides/start.md".
function foldersAbove(path: string) {
  const names = path.split("/").slice(0, -1);
  return names.map((_, index) => names.slice(0, index + 1).join("/") + "/");
}

function Copies({ data, open }: { data: api.Code; open: Open }) {
  return (
    <Inline space="space.050" shouldWrap alignBlock="center">
      {data.copies.map((copy) => (
        // A tab for each copy. The line under a tab marks the copy that the page shows.
        <a key={copy.name} href={address(copy.name)} onClick={(event) => open(event, copy.name, "")} aria-current={copy.name === data.shown ? "page" : undefined}
          style={{ padding: `${token("space.075")} ${token("space.150")}`, textDecoration: "none", fontWeight: copy.name === data.shown ? 700 : 400,
            borderBottom: `3px solid ${copy.name === data.shown ? token("color.border.selected") : "transparent"}` }}>
          {copy.name === "github" ? `On GitHub: ${data.branch}` : `Local: ${copy.name}`}
        </a>
      ))}
    </Inline>
  );
}

// Opens a copy, a file or a commit without a new page, so the tree stays as the reader left it.
type Open = (event: MouseEvent, copy: string, path: string, commit?: string) => void;

// One line of the tree. `depth` moves the line to the right, one step for each folder above it.
function line(depth: number, chosen = false) {
  return {
    display: "flex", alignItems: "center", gap: token("space.075"), width: "100%", boxSizing: "border-box" as const, textAlign: "left" as const, cursor: "pointer",
    padding: `${token("space.025")} ${token("space.100")} ${token("space.025")} calc(${token("space.100")} + ${depth}rem)`,
    border: "none", borderRadius: token("radius.small"), font: "inherit", color: token("color.text"), textDecoration: "none",
    background: chosen ? token("color.background.selected") : "transparent", whiteSpace: "nowrap" as const,
  };
}

const dot = <span title="Differs from GitHub" style={{ width: "0.5rem", height: "0.5rem", borderRadius: "50%", flex: "none", background: token("color.icon.warning") }} />;

// The folders and files of one folder. An open folder shows its own folders and files below it.
function Tree({ data, folder, depth, opened, toggle, open }: { data: api.Code; folder: string; depth: number; opened: Set<string>; toggle: (folder: string) => void; open: Open }) {
  const inside = data.files.filter((file) => file.startsWith(folder)).map((file) => file.slice(folder.length));
  const folders = [...new Set(inside.filter((name) => name.includes("/")).map((name) => name.split("/")[0]))];
  const changed = (start: string) => data.changed.some((file) => file === start || file.startsWith(start + "/"));
  return (
    <>
      {folders.map((name) => (
        <div key={name}>
          <button type="button" aria-expanded={opened.has(`${folder}${name}/`)} onClick={() => toggle(`${folder}${name}/`)} style={line(depth)}>
            <span style={{ width: "0.75rem", flex: "none", color: token("color.text.subtle") }}>{opened.has(`${folder}${name}/`) ? "▾" : "▸"}</span>
            {name}
            {changed(folder + name) && dot}
          </button>
          {opened.has(`${folder}${name}/`) && <Tree data={data} folder={`${folder}${name}/`} depth={depth + 1} opened={opened} toggle={toggle} open={open} />}
        </div>
      ))}
      {inside.filter((name) => !name.includes("/")).map((name) => (
        <a key={name} href={address(data.shown, folder + name)} onClick={(event) => open(event, data.shown, folder + name)}
          aria-current={folder + name === data.path ? "page" : undefined} style={line(depth, folder + name === data.path)}>
          <span style={{ width: "0.75rem", flex: "none" }} />
          {name}
          {changed(folder + name) && dot}
        </a>
      ))}
    </>
  );
}

// The colours of the lanes of the commit graph. A lane keeps its colour from its top to its end.
const LANE_COLOURS = ["blue", "green", "orange", "purple", "teal", "magenta", "red", "lime"] as const;
const laneColour = (lane: number) => token(`color.icon.accent.${LANE_COLOURS[lane % LANE_COLOURS.length]}`);
const LANE = 14; // the width of one lane
const CIRCLE = 14; // how far the circle of a commit is below the top of its row
const laneX = (lane: number) => 10 + lane * LANE;

// The part of the graph beside one commit: the lanes that pass, the lanes that join in the circle and the lanes
// that leave it. A curve stays in the top of the row, and below it each lane is a straight line, so a row can
// have any height.
function GraphPart({ row, local }: { row: GraphRow; local: boolean }) {
  const x = laneX(row.lane);
  return (
    <div style={{ position: "relative", flex: "none", width: laneX(row.lanes) }}>
      <svg width="100%" height="100%" style={{ position: "absolute", inset: 0 }} fill="none" strokeWidth={2}>
        {row.through.map((lane) => <line key={`t${lane}`} x1={laneX(lane)} x2={laneX(lane)} y1={0} y2="100%" stroke={laneColour(lane)} />)}
        {row.from.map((lane) => <path key={`f${lane}`} d={`M ${laneX(lane)} 0 C ${laneX(lane)} ${CIRCLE * 0.7}, ${x} ${CIRCLE * 0.3}, ${x} ${CIRCLE}`} stroke={laneColour(lane)} />)}
        {row.to.map((lane) => (
          <g key={`d${lane}`} stroke={laneColour(lane)}>
            <path d={`M ${x} ${CIRCLE} C ${x} ${CIRCLE * 1.7}, ${laneX(lane)} ${CIRCLE * 1.3}, ${laneX(lane)} ${CIRCLE * 2}`} />
            <line x1={laneX(lane)} x2={laneX(lane)} y1={CIRCLE * 2} y2="100%" />
          </g>
        ))}
        {/* A filled circle is a commit that GitHub has. An empty circle is a local commit. */}
        <circle cx={x} cy={CIRCLE} r={4.5} stroke={laneColour(row.lane)} fill={local ? token("elevation.surface.sunken") : laneColour(row.lane)} />
      </svg>
    </div>
  );
}

// The name of a branch that points at a commit, with a colour for its kind.
// A long name goes to a second line, so the reader sees all of it.
function Branch({ name }: { name: string }) {
  const [text, colour] =
    name === "HEAD" ? ["this copy", "success"] as const
    : name.startsWith("origin/") ? [`GitHub: ${name.slice(7)}`, "information"] as const
    : name.startsWith("tag: ") ? [`tag: ${name.slice(5)}`, "discovery"] as const
    : [`local: ${name}`, "warning"] as const;
  return (
    <span style={{ padding: `0 ${token("space.050")}`, borderRadius: token("radius.small"), fontSize: "0.75rem", fontWeight: 600, overflowWrap: "anywhere",
      background: token(`color.background.${colour}`), color: token(`color.text.${colour}`) }}>
      {text}
    </span>
  );
}

// The history of the copy and of each branch, drawn as the commit graph of a code editor. Each branch has a lane
// with its own colour. The chosen commit shows its files below it.
function History({ data, open }: { data: api.Code; open: Open }) {
  const rows = graphRows(data.commits);
  return (
    <>
      {data.commits.map((commit, index) => {
        const chosen = commit.id === data.commit;
        return (
          <div key={commit.id} style={{ display: "flex" }}>
            <GraphPart row={rows[index]} local={commit.local} />
            <div style={{ flex: 1, minWidth: 0, paddingBottom: token("space.050") }}>
              <a href={address(data.shown, "", chosen ? "" : commit.id)} onClick={(event) => open(event, data.shown, "", chosen ? "" : commit.id)}
                aria-expanded={chosen} style={{ ...line(0, chosen && !data.path), display: "block", whiteSpace: "normal", overflowWrap: "anywhere" }}>
                {/* The full title shows: a long title goes to a second line. */}
                <div style={{ fontWeight: 600 }}>{commit.subject}</div>
                {commit.refs.length > 0 && (
                  <div style={{ display: "flex", flexWrap: "wrap", gap: token("space.050"), margin: `${token("space.025")} 0` }}>
                    {commit.refs.map((name) => <Branch key={name} name={name} />)}
                  </div>
                )}
                <div style={{ fontSize: "0.75rem", color: token("color.text.subtle") }}>
                  {commit.local ? "local · " : ""}{commit.id.slice(0, 7)} · {new Date(commit.date).toLocaleDateString()} · {commit.author}
                </div>
              </a>
              {chosen && data.files.map((file) => (
                <a key={file} href={address(data.shown, file, commit.id)} onClick={(event) => open(event, data.shown, file, commit.id)} style={{ ...line(1, file === data.path), whiteSpace: "normal", overflowWrap: "anywhere" }}>
                  {file}
                </a>
              ))}
              {chosen && data.files.length === 0 && <div style={line(1)}>This commit changed no file.</div>}
            </div>
          </div>
        );
      })}
    </>
  );
}

// The files whose path holds the typed text, as one list.
function Found({ data, text, open }: { data: api.Code; text: string; open: Open }) {
  const found = data.files.filter((file) => file.toLowerCase().includes(text.toLowerCase()));
  return (
    <>
      {found.slice(0, MOST_FOUND).map((file) => (
        <a key={file} href={address(data.shown, file)} onClick={(event) => open(event, data.shown, file)} style={line(0, file === data.path)}>
          {file}
          {data.changed.includes(file) && dot}
        </a>
      ))}
      {found.length === 0 && <div style={line(0)}>No file has this text in its name.</div>}
      {found.length > MOST_FOUND && <div style={line(0)}>{found.length - MOST_FOUND} more files. Type more of the name.</div>}
    </>
  );
}

function File({ data, unsaved }: { data: api.Code; unsaved: MutableRefObject<boolean> }) {
  const file = data.file!;
  // A Markdown file and an SVG picture are text with a second view: the formatted text or the picture.
  const markdown = file.html !== null && file.kind === "text";
  const picture = file.kind === "image";
  const twoViews = markdown || (picture && !file.binary);
  const raw = `/api/code/raw?copy=${encodeURIComponent(data.shown)}&path=${encodeURIComponent(data.path)}${data.commit ? `&commit=${data.commit}` : ""}`;
  // The text that the reader changed and did not save; null when the editor shows the file as it is.
  const [draft, setDraft] = useState<string | null>(null);
  // A file with two views opens in its second view. A file of a commit opens with its changes.
  const [editing, setEditing] = useState(data.commit !== "" || !twoViews);
  const [changes, setChanges] = useState(false);
  const [preview, setPreview] = useState(file.html ?? "");
  const [problem, setProblem] = useState("");
  // The address of the pull request, when a save could not go to the work branch directly.
  const [pullRequest, setPullRequest] = useState("");
  const [saving, setSaving] = useState(false);
  const onGitHub = data.shown === "github";
  const text = draft ?? file.text;
  const readable = !file.binary && !file.too_large && file.kind !== "pdf" && file.kind !== "document";
  // The page shows the file itself, not its text: a picture, a PDF, or the text of a document.
  const viewer = !editing || file.binary || file.kind === "pdf" || file.kind === "document" ? file.kind : "text";
  // A file of a commit shows what the commit changed in it. The reader cannot change the past.
  const old = data.commit !== "";
  unsaved.current = draft !== null;

  // The preview of a Markdown file follows the typed text, a short time after the last key.
  useEffect(() => {
    if (!markdown || draft === null) return setPreview(file.html ?? "");
    const wait = setTimeout(async () => {
      const answer = await send("/api/code/preview", { text: draft });
      if (!answer.problem) setPreview(answer.html);
    }, 300);
    return () => clearTimeout(wait);
  }, [draft, file.html]);

  async function save() {
    if (draft === null || saving) return;
    setSaving(true);
    const answer = await send("/api/code/save", { csrf: data.csrf, key: crypto.randomUUID(), copy: data.shown, path: data.path, text: draft });
    setSaving(false);
    setProblem(answer.problem);
    if (answer.problem) return;
    setPullRequest(answer.url ?? "");
    // The page shows the saved text until the board sends the file again. A change in a pull request is not in
    // the copy yet, so the file stays as it is on GitHub.
    if (!answer.url) file.text = draft;
    setDraft(null);
    dispatchEvent(new Event("refresh"));
  }

  return (
    <div style={{ display: "flex", flexDirection: "column", minWidth: 0, minHeight: 0 }}>
      <div style={{ display: "flex", alignItems: "center", gap: token("space.100"), flexWrap: "wrap", padding: token("space.100"), borderBottom: border }}>
        <span style={{ fontFamily: token("font.family.code"), fontWeight: 600, marginRight: "auto" }}>{data.path}</span>
        {draft !== null && <Lozenge appearance="moved">Not saved</Lozenge>}
        {old && <Lozenge>Commit {data.commit.slice(0, 7)}</Lozenge>}
        {readable && twoViews && <Button isSelected={!editing} onClick={() => setEditing(false)}>{picture ? "Picture" : "Formatted"}</Button>}
        {readable && twoViews && <Button isSelected={editing} onClick={() => setEditing(true)}>{old ? "Changes" : "Edit"}</Button>}
        {readable && editing && !old && text !== file.before && (
          <Button isSelected={changes} onClick={() => setChanges(!changes)}>Changes from GitHub</Button>
        )}
        {draft !== null && <Button onClick={() => { setDraft(null); setProblem(""); }}>Discard</Button>}
        {readable && editing && !old && (
          <Button appearance="primary" isDisabled={draft === null} isLoading={saving} onClick={save}>{onGitHub ? "Save to GitHub" : "Save in the local copy"}</Button>
        )}
      </div>
      {problem && <SectionMessage appearance="error" title="The file is not saved"><p>{problem}</p></SectionMessage>}
      {pullRequest && (
        <SectionMessage appearance="success" title="Your change is in a pull request">
          <p>GitHub does not allow a direct change of the branch {data.branch}. The board opened a pull request with your change: <a href={pullRequest} target="_blank" rel="noreferrer">{pullRequest}</a>. The file changes here after the pull request is merged.</p>
        </SectionMessage>
      )}
      {draft !== null && (
        <div style={{ padding: `${token("space.050")} ${token("space.100")}`, borderBottom: border }}>
          <Text size="small" color="color.text.subtle">
            {onGitHub
              ? `A save makes one commit on the branch ${data.branch} and sends it to GitHub at once.`
              : `A save changes the file only in the worktree of ${data.shown}. The agent of that session gets the change.`}
          </Text>
        </div>
      )}
      {viewer === "image" ? (
        <div style={{ flex: 1, minHeight: 0, overflow: "auto", display: "grid", placeItems: "center", padding: token("space.300"), background: token("elevation.surface.sunken") }}>
          {/* Light squares behind the picture, so a dark picture and a clear picture show in the dark theme too. */}
          <img src={raw} alt={data.path} style={{ maxWidth: "100%", background: "repeating-conic-gradient(#e6e6e6 0% 25%, #ffffff 0% 50%) 0 0 / 16px 16px" }} />
        </div>
      ) : viewer === "pdf" ? (
        <iframe src={raw} title={data.path} style={{ flex: 1, minHeight: 0, width: "100%", border: "none" }} />
      ) : viewer === "document" ? (
        // The board made this HTML from the text of the document and escaped the text (file_views.py).
        <div className="help-text" style={{ flex: 1, minHeight: 0, overflow: "auto", padding: `${token("space.100")} ${token("space.300")}` }} dangerouslySetInnerHTML={{ __html: file.html ?? "" }} />
      ) : !readable ? (
        <div style={{ padding: token("space.200") }}>
          <Text>{file.binary ? "This file is not text. The page cannot show it." : "This file is larger than 1 MB. The page does not show it."}</Text>
        </div>
      ) : (
        // A Markdown file in the editor has its formatted text beside it.
        <div style={{ flex: 1, minHeight: 0, display: "grid", gridTemplateColumns: editing && markdown && !old ? "1fr 1fr" : "1fr" }}>
          {editing && (
            <div style={{ minWidth: 0, minHeight: 0, overflow: "hidden" }}>
              <Suspense fallback={<p>Loading…</p>}>
                <Editor name={data.path} text={text} original={old || changes ? file.before : null} readOnly={old} onChange={(now) => setDraft(now === file.text ? null : now)} onSave={save} />
              </Suspense>
            </div>
          )}
          {markdown && !(old && editing) && (
            // The board escaped the text of the file before it added the formatting (chat_format.py).
            <div className="help-text" style={{ overflow: "auto", minWidth: 0, padding: `${token("space.100")} ${token("space.300")}`, borderLeft: editing ? border : undefined }}
              dangerouslySetInnerHTML={{ __html: preview }} />
          )}
        </div>
      )}
    </div>
  );
}

export default function Code({ data }: { data: api.Code }) {
  // The folders that the tree shows open. A file that opens also opens the folders above it.
  const [opened, setOpened] = useState(new Set(foldersAbove(data.path)));
  const [search, setSearch] = useState("");
  // The left part shows the files or the history. An address with a commit opens the history.
  const [history, setHistory] = useState(data.commit !== "");
  const [problem, setProblem] = useState("");
  const [pulling, setPulling] = useState(false);
  // True while the editor holds text that is not saved.
  const unsaved = useRef(false);
  const shown = data.copies.find((copy) => copy.name === data.shown);

  useEffect(() => setOpened((before) => new Set([...before, ...foldersAbove(data.path)])), [data.path]);

  // The browser asks before it closes a page with text that is not saved.
  useEffect(() => {
    const ask = (event: BeforeUnloadEvent) => { if (unsaved.current) event.preventDefault(); };
    addEventListener("beforeunload", ask);
    return () => removeEventListener("beforeunload", ask);
  }, []);

  const open: Open = (event, copy, path, commit = "") => {
    if (event.button || event.metaKey || event.ctrlKey || event.shiftKey) return; // the browser opens a new tab
    event.preventDefault();
    if (unsaved.current && !confirm("The file has changes that are not saved. Open the other file and lose the changes?")) return;
    unsaved.current = false;
    window.history.pushState(null, "", address(copy, path, commit));
    dispatchEvent(new Event("refresh"));
  };

  const toggle = (folder: string) => setOpened((before) => {
    const after = new Set(before);
    if (!after.delete(folder)) after.add(folder);
    return after;
  });

  async function pull() {
    setPulling(true);
    setProblem(await command("/api/code/pull", data.csrf));
    setPulling(false);
    dispatchEvent(new Event("refresh"));
  }

  return (
    <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column", gap: token("space.100"), padding: `0 ${token("space.300")} ${token("space.200")}` }}>
      <Inline space="space.150" alignBlock="center" shouldWrap>
        <Text weight="bold">{data.repository || "No repository"}</Text>
        <Copies data={data} open={open} />
        {shown && <Lozenge appearance={shown.ahead + shown.changed ? "moved" : "success"}>{difference(shown)}</Lozenge>}
        {shown && <Text color="color.text.subtle">Commit {shown.commit}</Text>}
        {data.repository && <Button isLoading={pulling} onClick={pull}>{data.copies.length ? "Pull from GitHub" : "Pull the project"}</Button>}
      </Inline>
      {data.error && <SectionMessage appearance="error" title="The files did not load"><p>{data.error}</p></SectionMessage>}
      {problem && <SectionMessage appearance="error" title="The pull failed"><p>{problem}</p></SectionMessage>}
      {!data.error && data.repository && data.copies.length === 0 && (
        <SectionMessage title="The project is not on this machine yet">
          <p>Push “Pull the project”. The board then gets the branch {data.branch} of {data.repository} from GitHub.</p>
        </SectionMessage>
      )}
      {data.copies.length > 0 && (
        <div style={{ flex: 1, minHeight: 0, display: "grid", gridTemplateColumns: `${history ? "24rem" : "17rem"} minmax(0, 1fr)`, border, borderRadius: token("radius.small"), overflow: "hidden" }}>
          <div style={{ display: "flex", flexDirection: "column", minHeight: 0, borderRight: border, background: token("elevation.surface.sunken") }}>
            <div style={{ display: "flex", gap: token("space.050"), padding: `${token("space.100")} ${token("space.100")} 0` }}>
              {/* The files as they are now have no commit in the address. */}
              <div style={{ flex: 1, minWidth: 0 }}><Button isSelected={!history} shouldFitContainer onClick={(event) => { setHistory(false); if (data.commit) open(event, data.shown, ""); }}>Files</Button></div>
              <div style={{ flex: 1, minWidth: 0 }}><Button isSelected={history} shouldFitContainer onClick={() => setHistory(true)}>History</Button></div>
            </div>
            {!history && (
              <div style={{ padding: `${token("space.100")} ${token("space.100")} 0` }}>
                <Textfield aria-label="Find a file by its name" placeholder="Find a file" isCompact value={search} onChange={(event) => setSearch(event.currentTarget.value)} />
              </div>
            )}
            <nav aria-label={history ? "History" : "Files"} style={{ flex: 1, overflow: "auto", padding: `${token("space.100")} 0` }}>
              {history ? <History data={data} open={open} />
                : data.commit ? null
                : search ? <Found data={data} text={search} open={open} />
                : <Tree data={data} folder="" depth={0} opened={opened} toggle={toggle} open={open} />}
            </nav>
          </div>
          {/* A new file is a new part, so the text of an edit does not go to another file. */}
          {data.file ? <File key={`${data.shown}/${data.commit}/${data.path}`} data={data} unsaved={unsaved} /> : (
            <div style={{ padding: token("space.300") }}>
              <Text color="color.text.subtle">{history ? "Choose a commit on the left, then one of its files. The page shows what the commit changed." : "Choose a file on the left."}</Text>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
