// The start of each page that React draws. The board sends the same document for each of these pages (board.py,
// react_page). This script reads the URL, gets the data from the board, and draws the page in the page shell.
import "@atlaskit/css-reset";
import type { ReactNode } from "react";
import { createRoot } from "react-dom/client";
import SectionMessage from "@atlaskit/section-message";
import { setGlobalTheme } from "@atlaskit/tokens/set-global-theme";
import type * as api from "./api";
import Agents from "./Agents";
import Alerts from "./Alerts";
import Code from "./Code";
import Departments from "./Departments";
import FactoryTalk from "./FactoryTalk";
import Measures from "./Measures";
import Floor from "./Floor";
import Help from "./Help";
import Settings from "./Settings";
import Quality from "./Quality";
import Improvements from "./Improvements";
import PersonalSettings from "./PersonalSettings";
import Plans from "./Plans";
import Roadmap from "./Roadmap";
import Search from "./Search";
import Shell from "./Shell";
import Usage from "./Usage";
import WorkItem from "./WorkItem";
import WorkList from "./WorkList";

async function load<T>(path: string): Promise<T> {
  // A board that does not answer in 10 seconds counts as a failed load, so the page header can say so.
  const response = await fetch(path, { signal: AbortSignal.timeout(10000) });
  // The board sends a reader whose session ended to the sign-in page.
  if (response.redirected) location.assign(response.url);
  if (response.redirected || !response.ok) throw new Error(`${path} answered ${response.status}`);
  return response.json();
}

// "My actions", "Completed to-dos" and "New requests" are views of the Work page. One route has the data of each.
const workList = async () => <WorkList data={await load<api.WorkList>("/api/work" + location.search)} />;

let help: api.Help | undefined;

// Each area of Measures: its name in the address, the heading of its page, and how to draw it.
const measureAreas: Record<string, { title: string; draw: () => Promise<ReactNode> }> = {
  QA: { title: "Quality", draw: async () => <Quality data={await load<api.Quality>(`/api/measures/quality${location.search}`)} /> },
  "Factory flow": { title: "Factory flow", draw: async () => <Measures data={await load<api.Flow>(`/api/measures/flow${location.search}`)} /> },
  Usage: { title: "Usage", draw: async () => <Usage data={await load<api.UsageMeasures>(`/api/measures/usage${location.search}`)} /> },
};

// Each page: its heading, its section of the menu, and how to get its data and draw it. A wide page fills the window.
// A still page has text that does not change while it is open.
const pages: Record<string, { title: string; section: "Work" | "Measures" | "Manage"; wide?: boolean; still?: boolean; draw: () => Promise<ReactNode> }> = {
  "/": {
    title: "Factory floor",
    section: "Work",
    // The filters of the floor are in the query of the address, and the board reads them from there.
    draw: async () => <Floor data={await load<api.Floor>("/api/floor" + location.search)} />,
  },
  "/?view=actions": { title: "My actions", section: "Work", draw: workList },
  "/?view=completed": { title: "Completed to-dos", section: "Work", draw: workList },
  "/?view=triage": { title: "New requests", section: "Work", draw: workList },
  "/agents": {
    title: "Agents",
    section: "Manage",
    draw: async () => <Agents data={await load<api.Agents>("/api/agents")} />,
  },
  "/alerts": {
    title: "Alerts",
    section: "Manage",
    draw: async () => <Alerts data={await load<api.Alerts>("/api/alerts")} />,
  },
  "/code": {
    title: "Code",
    section: "Work",
    wide: true,
    // The address names the copy of the repository and the file.
    draw: async () => <Code data={await load<api.Code>("/api/code" + location.search)} />,
  },
  "/plans": {
    title: "Plans",
    section: "Work",
    draw: async () => <Plans data={await load<api.Plans>("/api/plans")} />,
  },
  "/departments": {
    title: "Departments",
    section: "Manage",
    draw: async () => <Departments data={await load<api.Departments>("/api/departments")} />,
  },
  "/factory/talk": {
    title: "Talk to the factory",
    section: "Work",
    draw: async () => <FactoryTalk data={await load<api.FactoryTalk>("/api/factory/talk")} />,
  },
  "/help": {
    title: "Help",
    section: "Manage",
    still: true,
    // The help text changes only with a new release of the board, so the page gets it one time.
    draw: async () => <Help data={(help ??= await load<api.Help>("/api/help"))} />,
  },
  "/operations": {
    title: "Settings",
    section: "Manage",
    // The address can hold the receipt of a save, and the board reads it from there.
    draw: async () => <Settings data={await load<api.Operations>("/api/operations" + location.search)} />,
  },
  // Measures has one page for each area, and the address names the area.
  "/measures": {
    title: "Measures",
    section: "Measures",
    async draw() {
      // The board sends this page only for an area that it knows. It opens Quality when the address names no area.
      const area = measureAreas[new URLSearchParams(location.search).get("area") ?? "QA"];
      this.title = area.title;
      document.title = `${area.title} · Gemba Factory`;
      return area.draw();
    },
  },
  "/roadmap": {
    title: "Roadmap",
    section: "Work",
    wide: true,
    // The address holds the board, the zoom, the search text and the finished work that the reader chose.
    draw: async () => <Roadmap data={await load<api.Roadmap>("/api/roadmap" + location.search)} />,
  },
  "/improvements": {
    title: "Improvements",
    section: "Work",
    draw: async () => <Improvements data={await load<api.Improvements>("/api/improvements")} />,
  },
  "/search": {
    title: "Search",
    section: "Work",
    draw: async () => <Search data={await load<api.Search>("/api/search" + location.search)} />,
  },
  "/personal-settings": {
    title: "Personal settings",
    section: "Manage",
    draw: async () => <PersonalSettings data={await load<api.PersonalSettings>("/api/personal-settings" + location.search)} />,
  },
  // The page of one work item, /work/<number>.
  "/work/": {
    title: "Work item",
    section: "Work",
    async draw() {
      // The address can hold the receipt of a save, and the board reads it from there.
      const data = await load<api.WorkItem>("/api" + location.pathname + location.search);
      // The heading of the page and the name of the tab are the item.
      this.title = `GF-${data.id} ${data.title}`;
      document.title = `${this.title} · Gemba Factory`;
      return <WorkItem data={data} />;
    },
  },
};

// The page that draws an address. An address without a page gets its document from the board.
function pageAt(address: { pathname: string; search: string }) {
  // The address of the Work page names its view. Without a view, the page is the Factory floor.
  const view = new URLSearchParams(address.search).get("view");
  // One page draws each work item.
  const path = address.pathname.replace(/^\/work\/\d+$/, "/work/");
  return pages[path === "/" && view && view !== "floor" ? `/?view=${view}` : path];
}

// The address of the page without the place in the page.
const here = () => location.pathname + location.search;

async function start() {
  const root = createRoot(document.getElementById("root")!);
  // The page of the address, and that address. A page can change its own title, so each visit gets a copy.
  let page = { ...pageAt(location) };
  let address = here();
  document.title = `${page.title} · Gemba Factory`;
  // The data of the last load that passed, and its time. A load that fails keeps this data on the page, and the
  // page header then tells the reader since when the data is not current. After a page change, the content is
  // empty until the first load of the new page passes.
  let shown: { shell: api.Shell; content: ReactNode | undefined; at: Date } | undefined;

  async function draw() {
    let current = true;
    // A page can change the query of its address, for example for a filter. The load is for this address.
    address = here();
    const loaded = address;
    try {
      const [shell, content] = await Promise.all([load<api.Shell>("/api/shell"), page.draw()]);
      // The address changed during the load. The new address has its own load.
      if (here() !== loaded) return;
      shown = { shell, content, at: new Date() };
    } catch (error) {
      if (here() !== loaded) return;
      current = false;
      console.error(error);
    }
    await show(current);
  }

  async function show(current: boolean) {
    const failed = (
      <SectionMessage appearance="error" title="The page did not load">
        <p>The board did not answer. Check your connection. The page tries again every 5 seconds.</p>
      </SectionMessage>
    );
    // The theme's colours load as a separate file. Until it is loaded, the Atlaskit parts show their light fallback
    // colours, so the page waits for it: else a dark page flashes white on each page change.
    await setGlobalTheme({ colorMode: !shown || shown.shell.theme === "system" ? "auto" : shown.shell.theme }).catch(console.error);
    root.render(
      shown ? (
        <Shell shell={shown.shell} section={page.section} title={page.title} updated={shown.at} current={current} wide={page.wide} still={page.still}>
          {shown.content ?? (current ? <p>Loading…</p> : failed)}
        </Shell>
      ) : (
        failed
      ),
    );
  }

  // The page keeps itself current: it gets its data again every 5 seconds while the reader can see the tab.
  // React changes only the parts of the page whose data changed, so the reader keeps the scroll position.
  // A page that changed something asks for its data at once: dispatchEvent(new Event("refresh")).
  let wake = () => {};
  let asked = false; // a page asked while a load was in progress
  addEventListener("refresh", () => {
    asked = true;
    wake();
  });

  // A change to a different React page does not load a new document: a new document is an empty window until its
  // script and data arrive. The shell stays on the page, and only the content waits for the data.
  function changePage() {
    if (here() === address) return; // only the place in the page changed
    address = here();
    page = { ...pageAt(location) };
    document.title = `${page.title} · Gemba Factory`;
    if (shown) shown = { ...shown, content: undefined };
    scrollTo(0, 0);
    show(true);
    dispatchEvent(new Event("refresh"));
  }
  addEventListener("popstate", changePage);
  addEventListener("click", (event) => {
    const link = (event.target as Element).closest<HTMLAnchorElement>("a[href]");
    // The browser keeps its own work: a new tab, a download, a different site, and a page that the board makes.
    if (!link || event.defaultPrevented || event.button || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    if (link.target || link.hasAttribute("download") || link.origin !== location.origin || !pageAt(link)) return;
    event.preventDefault();
    if (link.pathname + link.search === here()) {
      // A link to this page: go to the place that it names, or get the data again.
      if (link.hash) location.hash = link.hash;
      else dispatchEvent(new Event("refresh"));
      return;
    }
    history.pushState(null, "", link.href);
    changePage();
  });

  for (;;) {
    asked = false;
    if (!document.hidden || !shown?.content) await draw();
    if (!asked) {
      await new Promise<void>((done) => {
        wake = done;
        setTimeout(done, 5000);
      });
    }
  }
}

start();
