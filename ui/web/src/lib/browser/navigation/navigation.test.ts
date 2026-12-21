// meiva:note
// The home page's address grammar: `?agent_id=` names a conversation and wins over `?new=1`, which
// names the New Agent view only on its own; a login detour carries exactly one of the two.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
import { describe, expect, it } from "vitest";

import { homeLoginSearch, readsNewAgent } from "./navigation";

describe("readsNewAgent", () => {
  it.each([
    ["?new=1", true],
    ["?new=1&lines=3", true],
    ["", false],
    ["?new=0", false],
    ["?new=1&new=1", false],
    ["?new=1&agent_id=9680", false],
    ["?agent_id=", false],
  ])("%s → %s", (search, expected) => {
    expect(readsNewAgent(search)).toBe(expected);
  });
});

describe("homeLoginSearch", () => {
  it.each([
    ["", ""],
    ["?new=1", "?new=1"],
    ["?agent_id=9680", "?agent_id=9680"],
    ["?agent_id=0190a000-0000-7000-8000-00000045a180", "?agent_id=0190a000-0000-7000-8000-00000045a180"],
    ["?agent_id=07", "?agent_id="],
    ["?agent_id=1&agent_id=2", "?agent_id="],
    ["?new=1&agent_id=9680", "?agent_id=9680"],
    ["?new=yes", ""],
  ])("%s → %s", (search, expected) => {
    expect(homeLoginSearch(search)).toBe(expected);
  });
});
