import { describe, expect, it } from "vitest";

import {
  addPendingLabel,
  EMPTY_OPTIMISTIC_LABELS,
  projectRosterLabels,
  pruneSettledLabels,
  removePendingLabel,
  settlePendingLabel,
  type OptimisticLabelState,
} from "./optimistic-label";

const AGENT_A = "0190a000-0000-7000-8000-000000000001" as const;

function projectOne(
  serverLabel: string | undefined,
  state: OptimisticLabelState,
  pollStartedAtSeq?: number,
) {
  return projectRosterLabels([{ agent: AGENT_A, label: serverLabel }], state, pollStartedAtSeq)[0].label;
}

describe("optimistic-label", () => {
  it("projects pending and settled optimistic labels without stale rollback or out-of-order clobber", () => {
    let state = addPendingLabel(EMPTY_OPTIMISTIC_LABELS, { id: 1, agent: AGENT_A, label: "First" });
    state = addPendingLabel(state, { id: 2, agent: AGENT_A, label: "Second" });
    expect(projectOne("Original", state, 0)).toBe("Second");

    // Newer write settles first; pending older write and stale poll must not overwrite "Second".
    state = settlePendingLabel(state, 2, "Second", 1);
    expect(projectOne("Original", state, 0)).toBe("Second");

    // Older write arrives late and must not overwrite newer settled label "Second".
    state = settlePendingLabel(state, 1, "First", 2);
    expect(projectOne("Original", state, 0)).toBe("Second");

    // Post-settle poll returning a genuinely different server label converges.
    const pruned = pruneSettledLabels(state, [{ agent: AGENT_A, label: "ServerChanged" }], 1);
    expect(pruned.settled.size).toBe(0);
    expect(projectOne("ServerChanged", pruned, 1)).toBe("ServerChanged");

    // Clearing a label projects undefined immediately and rolls back on failure.
    const clearing = addPendingLabel(EMPTY_OPTIMISTIC_LABELS, { id: 3, agent: AGENT_A, label: null });
    expect(projectOne("Original", clearing)).toBeUndefined();
    expect(projectOne("Original", removePendingLabel(clearing, 3))).toBe("Original");
  });
});
