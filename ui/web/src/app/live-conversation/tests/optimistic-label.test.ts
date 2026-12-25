import { describe, expect, it } from "vitest";

import {
  addPendingLabel,
  EMPTY_OPTIMISTIC_LABELS,
  projectRosterLabels,
  pruneSettledLabels,
  removePendingLabel,
  settlePendingLabel,
  type OptimisticLabelState,
} from "../optimistic-label";

const AGENT_A = "0190a000-0000-7000-8000-000000000001" as const;
const AT = { node: "mini", seq: 2 };

function projectOne(
  serverLabel: string | undefined,
  state: OptimisticLabelState,
) {
  return projectRosterLabels([{ agent: AGENT_A, label: serverLabel }], state)[0].label;
}

describe("optimistic-label", () => {
  it("projects pending and settled optimistic labels without stale rollback or out-of-order clobber", () => {
    let state = addPendingLabel(EMPTY_OPTIMISTIC_LABELS, { id: 1, agent: AGENT_A, label: "First" });
    state = addPendingLabel(state, { id: 2, agent: AGENT_A, label: "Second" });
    expect(projectOne("Original", state)).toBe("Second");

    // Newer write settles first; pending older write and stale poll must not overwrite "Second".
    state = settlePendingLabel(state, 2, "Second", AT);
    expect(projectOne("Original", state)).toBe("Second");

    // Older write arrives late and must not overwrite newer settled label "Second".
    state = settlePendingLabel(state, 1, "First", { node: "mini", seq: 3 });
    expect(projectOne("Original", state)).toBe("Second");

    // Once the rows include the write, whatever they say is shown.
    expect(pruneSettledLabels(state, () => false)).toBe(state);
    const pruned = pruneSettledLabels(state, (at) => at.seq <= AT.seq);
    expect(projectOne("ServerChanged", pruned)).toBe("ServerChanged");

    // Clearing a label projects undefined immediately and rolls back on failure.
    const clearing = addPendingLabel(EMPTY_OPTIMISTIC_LABELS, { id: 3, agent: AGENT_A, label: null });
    expect(projectOne("Original", clearing)).toBeUndefined();
    expect(projectOne("Original", removePendingLabel(clearing, 3))).toBe("Original");
  });
});
