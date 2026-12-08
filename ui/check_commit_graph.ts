// The self-check of the commit graph of the Code page. Run it by hand after a change to src/commitGraph.ts:
//   node --experimental-strip-types check_commit_graph.ts     (Node.js 22.6 or later)
import { graphRows } from "./src/commitGraph.ts";

// m is a merge of the branches a and b, and both started at the commit base.
const rows = graphRows([
  { id: "m", parents: ["a", "b"] },
  { id: "b", parents: ["base"] },
  { id: "a", parents: ["base"] },
  { id: "base", parents: [] },
]);
// For each commit: its lane, the lanes that pass, the lanes that end in it and the lanes that leave it.
const found = rows.map((row) => [row.lane, row.through, row.from, row.to]);
const expected = [[0, [], [], [0, 1]], [1, [0], [1], [1]], [0, [1], [0], [1]], [1, [], [1], []]];
if (JSON.stringify(found) !== JSON.stringify(expected)) throw new Error(JSON.stringify(found));
console.log("commit graph: ok");
