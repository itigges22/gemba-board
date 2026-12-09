// The Settings page, at the address /operations. GET /api/operations gives the data (settings_routes.py, api_operations).
// operations_page.py makes the parts and tells which forms the reader gets.
// The page answers one question: how is the factory set up now, and where do I change it?
// The top line tells whether the autopilot is on. The list of groups shows one group at a time. A part of a group
// shows each setting with its present value. The details of a setting, a form and the records are behind a click.
import { useEffect, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import Button from "@atlaskit/button/new";
import Heading from "@atlaskit/heading";
import Lozenge from "@atlaskit/lozenge";
import { Inline, Stack, Text } from "@atlaskit/primitives/compiled";
import SectionMessage from "@atlaskit/section-message";
import { token } from "@atlaskit/tokens";
import type * as api from "./api";
import { card } from "./Floor";
import { Table } from "./Table";
import { Form } from "./WorkItem";

// The group that the page shows first. Its first part is the switch of the autopilot, which has the id "autopilot".
const FIRST_GROUP = "Autopilot";
// Each part of this group is closed until the reader opens it.
const CLOSED_GROUP = "Advanced";

const clickable: CSSProperties = { cursor: "pointer" };
const behindClick: CSSProperties = { paddingTop: token("space.150") };
const line: CSSProperties = { borderTop: `1px solid ${token("color.border")}`, padding: `${token("space.100")} 0` };
// The name is at the left and the value at the right. On a narrow screen the value goes below the name.
const nameAndValue: CSSProperties = {
  display: "inline-flex", flexWrap: "wrap", justifyContent: "space-between", gap: token("space.100"),
  width: "calc(100% - 1.5rem)", verticalAlign: "top",
};
// The text that a click on a name shows starts below the name, not below the arrow.
const behindName: CSSProperties = { padding: `${token("space.100")} 0 0 1.5rem` };

// One setting: its name and its present value. A click shows the default, the end time, the last change and who
// can change it.
function Setting({ row }: { row: string[] }) {
  const [name, value, usual, ends, changed, editor] = row;
  return (
    <details style={line}>
      <summary style={clickable}>
        <span style={nameAndValue}>
          <Text>{name}</Text>
          <Text weight="bold">{value}</Text>
        </span>
      </summary>
      <div style={behindName}>
        <Text size="small" color="color.text.subtle">
          Default: {usual} · Ends: {ends} · Last change: {changed} · Who can change it: {editor}
        </Text>
      </div>
    </details>
  );
}

// One table of a part. It shows 10 rows, and the rest after a click. A cell keeps its line ends: a record of a
// release check has one fact on each line. A table with more than three columns does not fit on a phone. Each row
// of such a table shows its first and its last cell, and the other cells after a click.
function Records({ table }: { table: api.OperationsTable }) {
  const [all, setAll] = useState(false);
  if (table.rows.length === 0) return <Text color="color.text.subtle">{table.empty}</Text>;
  const rows = all ? table.rows : table.rows.slice(0, 10);
  return (
    <Stack space="space.100">
      {table.head.length > 3 ? (
        rows.map((row) => (
          <details key={row.join()} style={line}>
            <summary style={clickable}>
              <span style={nameAndValue}>
                <Text>{row[0]}</Text>
                <Text weight="bold">{row[row.length - 1]}</Text>
              </span>
            </summary>
            <div style={{ ...behindName, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
              {row.slice(1, -1).map((cell, place) => (
                <div key={table.head[place + 1]}>
                  <Text size="small" color="color.text.subtle">{table.head[place + 1]}: </Text>
                  <Text>{cell}</Text>
                </div>
              ))}
            </div>
          </details>
        ))
      ) : (
        <Table
          head={table.head}
          rows={rows.map((row) => row.map((cell) => <span style={{ whiteSpace: "pre-wrap" }}>{cell}</span>))}
        />
      )}
      {!all && table.rows.length > 10 && (
        <div><Button onClick={() => setAll(true)}>Show all {table.rows.length}</Button></div>
      )}
    </Stack>
  );
}

// One part of a group: what is in force, its settings, the forms that change it, and its records.
function Part({ part, csrf, closed }: { part: api.OperationsPart; csrf: string; closed: boolean }) {
  const title = (
    <Inline space="space.100" alignBlock="center" shouldWrap>
      <Heading size="small" as="h2">{part.title}</Heading>
      {part.now && <Text color="color.text.subtle">{part.now}</Text>}
    </Inline>
  );
  const records = part.tables.filter((table) => table.title);
  const content = (
    <Stack space="space.150">
      {part.notes.map((note) => <Text key={note} size="small" color="color.text.subtle">{note}</Text>)}
      {part.settings.length > 0 && <div>{part.settings.map((row) => <Setting key={row[0]} row={row} />)}</div>}
      {part.tables.filter((table) => !table.title).map((table) => <Records key={table.head.join()} table={table} />)}
      {part.links.map((link) => <a key={link.href} href={link.href}>{link.label}</a>)}
      {part.forms.map((form) => (
        <details key={form.action + form.title}>
          <summary style={clickable}>{form.title}</summary>
          <div style={{ ...behindClick, maxWidth: "32rem" }}><Form form={form} csrf={csrf} /></div>
        </details>
      ))}
      {records.length > 0 && (
        <details>
          <summary style={clickable}>History and records</summary>
          <div style={behindClick}>
            <Stack space="space.200">
              {records.map((table) => (
                <Stack key={table.title} space="space.100">
                  <Text weight="bold">{table.title}</Text>
                  <Records table={table} />
                </Stack>
              ))}
            </Stack>
          </div>
        </details>
      )}
    </Stack>
  );
  if (!closed) return <section id={part.id} style={card}><Stack space="space.150">{title}{content}</Stack></section>;
  return (
    <details id={part.id} style={card}>
      {/* The title is in a block of its own so that it stays on the line of the arrow. */}
      <summary style={clickable}><span style={{ display: "inline-block", verticalAlign: "middle" }}>{title}</span></summary>
      <div style={behindClick}>{content}</div>
    </details>
  );
}

// The switch of the autopilot, the number of agents and the work branch. This is the first thing of the
// first group.
function Autopilot({ data }: { data: api.Operations }) {
  const [turn, number, branch] = data.autopilot_forms;
  return (
    <section id="autopilot" style={card}>
      <Stack space="space.200">
        <Inline space="space.100" alignBlock="center" shouldWrap>
          <Heading size="medium" as="h2">Autopilot</Heading>
          <Lozenge appearance={data.autopilot_on ? "success" : "default"} isBold>{data.autopilot_on ? "On" : "Off"}</Lozenge>
        </Inline>
        <Text>
          {data.autopilot_on
            ? "The agents start the next item by themselves."
            : "No new work starts. An agent that works now continues until you stop it on its item."}
        </Text>
        {turn && <Form form={turn} csrf={data.csrf} />}
        <div style={line}>
          <Stack space="space.100">
            <Inline space="space.100" alignBlock="center" shouldWrap>
              <Text weight="bold">Agents at one time: {data.agents_limit}</Text>
              <Text color="color.text.subtle">{data.agents_working} at work now</Text>
            </Inline>
            {number && <div style={{ maxWidth: "20rem" }}><Form form={number} csrf={data.csrf} /></div>}
          </Stack>
        </div>
        <div style={line}>
          <Stack space="space.100">
            <Text weight="bold">
              {data.repository ? `The agents build in ${data.repository}` : "This project has no repository"}
            </Text>
            {branch && <div style={{ maxWidth: "20rem" }}><Form form={branch} csrf={data.csrf} /></div>}
          </Stack>
        </div>
      </Stack>
    </section>
  );
}

// A part with nothing in it for this reader is not shown.
function hasContent(part: api.OperationsPart) {
  return part.notes.length + part.links.length + part.settings.length + part.tables.length + part.forms.length > 0;
}

export default function Settings({ data }: { data: api.Operations }) {
  // The place in the address, as in /operations#settings-departments, names a part. The page shows the group of that part.
  const [place, setPlace] = useState(location.hash.slice(1));
  useEffect(() => {
    const read = () => setPlace(location.hash.slice(1));
    // A save shows its receipt at the top of the page, so the page goes there.
    const toTop = () => document.getElementById("content")?.scrollIntoView();
    addEventListener("hashchange", read);
    addEventListener("refresh", toTop);
    return () => {
      removeEventListener("hashchange", read);
      removeEventListener("refresh", toTop);
    };
  }, []);
  useEffect(() => {
    const part = document.getElementById(place);
    if (part instanceof HTMLDetailsElement) part.open = true;
    part?.scrollIntoView();
  }, [place]);

  const groups = [...new Set(data.parts.map((part) => part.group))];
  const open = data.parts.find((part) => part.id === place)?.group ?? FIRST_GROUP;
  const parts = data.parts.filter((part) => part.group === open && hasContent(part));
  // The link of a group goes to its first part.
  const start = (group: string) => (group === FIRST_GROUP ? "autopilot" : data.parts.find((part) => part.group === group)?.id);

  let content: ReactNode = parts.map((part) => <Part key={part.id} part={part} csrf={data.csrf} closed={open === CLOSED_GROUP} />);
  if (open !== FIRST_GROUP && parts.length === 0) content = <Text color="color.text.subtle">Nothing is set up in this group yet.</Text>;

  return (
    <Stack space="space.300">
      {data.saved && (
        <SectionMessage appearance="success" title={`Saved: ${data.saved}`}>
          {data.undo && <Form form={data.undo} csrf={data.csrf} />}
        </SectionMessage>
      )}

      <Inline space="space.100" alignBlock="center" shouldWrap>
        <Lozenge appearance={data.autopilot_on ? "success" : "default"} isBold>Autopilot {data.autopilot_on ? "on" : "off"}</Lozenge>
        <Text>Up to {data.agents_limit} agent{data.agents_limit === 1 ? "" : "s"} at one time</Text>
        <a href="/departments">See the agents</a>
      </Inline>

      <div style={{ display: "flex", flexWrap: "wrap", gap: token("space.300"), alignItems: "flex-start" }}>
        {/* The list of groups is a column at the left. On a phone it has the full width, with three groups in a line:
            a link is at least 6.5rem wide, and two links of that width do not fit in the column of 12rem. */}
        <nav aria-label="Groups of settings" style={{ flex: "1 0 12rem", maxWidth: "100%", display: "flex", flexWrap: "wrap", gap: token("space.050") }}>
          {groups.map((group) => (
            <a
              key={group}
              href={`#${start(group)}`}
              aria-current={group === open ? "page" : undefined}
              style={{
                flex: "1 0 6.5rem", padding: `${token("space.100")} ${token("space.150")}`, borderRadius: token("radius.medium"),
                textDecoration: "none", fontWeight: token("font.weight.medium"),
                color: token(group === open ? "color.text.selected" : "color.text.subtle"),
                background: group === open ? token("color.background.selected") : undefined,
              }}
            >
              {group}
            </a>
          ))}
        </nav>
        <div style={{ flex: "999 1 24rem", minWidth: 0 }}>
          <Stack space="space.200">
            {open === FIRST_GROUP && <Autopilot data={data} />}
            {content}
          </Stack>
        </div>
      </div>
    </Stack>
  );
}
