import { describe, expect, it } from "vitest";

import type { LiveConversationLink } from "@/lib/contracts/types";

import { visibleAgentTree } from "./live-tree";

const OLDER = "0190a000-0000-7000-8000-000000000001";
const NEWER = "0190b000-0000-7000-8000-000000000001";

function row(agent: string, alias: string | null): LiveConversationLink {
  return { agent, alias } as LiveConversationLink;
}

describe("visibleAgentTree order", () => {
  it("lists the newest birth first whatever the numbers say", () => {
    // The older Agent holds the higher number; the newer one has none yet.
    for (const agents of [
      [row(OLDER, "900"), row(NEWER, null)],
      [row(NEWER, null), row(OLDER, "900")],
    ]) {
      expect(visibleAgentTree(agents, false).roots.map((node) => node.link.agent)).toEqual([NEWER, OLDER]);
    }
  });
});
