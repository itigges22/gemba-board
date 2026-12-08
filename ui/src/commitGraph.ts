// The places of the lines in the commit graph of the Code page.
// A lane is one vertical line of the graph. A branch keeps its lane until it joins another branch.

export type GraphRow = {
  lane: number; // the lane of the circle of this commit
  through: number[]; // the lanes that pass this row from top to bottom
  from: number[]; // the lanes that come from above and end in the circle
  to: number[]; // the lanes that leave the circle downward, one for each parent
  lanes: number; // the number of lanes that this row uses
};

// One row for each commit. The commits come newest first, and each commit comes before its parents.
export function graphRows(commits: { id: string; parents: string[] }[]): GraphRow[] {
  // For each lane, the commit that the lane goes down to; null for a lane that is free.
  const lanes: (string | null)[] = [];
  const free = () => (lanes.includes(null) ? lanes.indexOf(null) : lanes.length);
  return commits.map((commit) => {
    const from = lanes.flatMap((id, lane) => (id === commit.id ? [lane] : []));
    const through = lanes.flatMap((id, lane) => (id !== null && id !== commit.id ? [lane] : []));
    // A commit that no shown commit has as its parent is the end of a branch. It starts a lane.
    const lane = from.length ? from[0] : free();
    for (const ended of from) lanes[ended] = null;
    lanes[lane] = null;
    const to = commit.parents.map((parent, index) => {
      // Two branches that started at the same commit go down to it in one lane.
      let down = lanes.indexOf(parent);
      if (down === -1) {
        down = index === 0 ? lane : free();
        lanes[down] = parent;
      }
      return down;
    });
    return { lane, through, from, to, lanes: Math.max(lane, ...through, ...from, ...to) + 1 };
  });
}
