import { describe, expect, it } from "vitest";

import type { LiveConversationLink } from "@/lib/contracts/types";

import { visibleAgentTree, type LiveNode } from "./live-tree";

const OLDEST = "0190a000-0000-7000-8000-000000000001";
const OLDER = "0190b000-0000-7000-8000-000000000001";
const NEWER = "0190c000-0000-7000-8000-000000000001";
const NEWEST = "0190d000-0000-7000-8000-000000000001";

function row(agent: string, alias: string | null, parent?: string, hidden = false): LiveConversationLink {
  return { agent, alias, parent: parent ? { agent: parent } : undefined, chat_view: { hidden } } as LiveConversationLink;
}

function shape(nodes: readonly LiveNode[]): unknown[] {
  return nodes.map((node) => node.children.length ? [node.link.agent, shape(node.children)] : node.link.agent);
}

describe("visibleAgentTree order", () => {
  it("lists the highest alias first, as numbers, whatever the birth order", () => {
    const agents = [row(OLDEST, "1000"), row(OLDER, "9"), row(NEWER, "9007199254740993"), row(NEWEST, "9007199254740992")];
    for (const roster of [agents, agents.toReversed()]) {
      expect(shape(visibleAgentTree(roster).roots)).toEqual([NEWER, NEWEST, OLDEST, OLDER]);
    }
  });

  it("lists Agents without an alias after the numbered ones, newest birth first", () => {
    const agents = [row(OLDEST, null), row(OLDER, "3"), row(NEWER, null)];
    for (const roster of [agents, agents.toReversed()]) {
      expect(shape(visibleAgentTree(roster).roots)).toEqual([OLDER, NEWER, OLDEST]);
    }
  });

  it("orders siblings only: a child with a higher alias stays under its parent", () => {
    const roster = [row(OLDEST, "1"), row(OLDER, "900", OLDEST), row(NEWER, "2"), row(NEWEST, "800", OLDEST)];
    expect(shape(visibleAgentTree(roster).roots)).toEqual([NEWER, [OLDEST, [OLDER, NEWEST]]]);
  });

  it("leaves hidden Agents out and keeps their children under the nearest visible ancestor", () => {
    const roster = [row(OLDEST, "1"), row(OLDER, "500", OLDEST, true), row(NEWER, "900", OLDER), row(NEWEST, "2")];
    expect(shape(visibleAgentTree(roster).roots)).toEqual([NEWEST, [OLDEST, [NEWER]]]);
  });
});
