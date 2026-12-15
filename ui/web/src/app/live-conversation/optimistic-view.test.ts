import { describe, expect, it } from "vitest";

import type { LiveChatViewState } from "@/lib/contracts/types";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";

import {
  applyOptimisticChatView,
  chatViewScope,
  chatViewsEqual,
  pruneSettledOverrides,
  resolveOptimisticChatView,
  type SettledChatViewOverride,
} from "./optimistic-view";

function makeView(overrides: Partial<LiveChatViewState> = {}): LiveChatViewState {
  return {
    hidden: false,
    unread: false,
    seen_id: "10",
    manual_unread_revision: null,
    ...overrides,
  };
}

function makeAgent(
  overrides: Partial<LiveChatAgent> = {},
): LiveChatAgent {
  return {
    agent: "0190a000-0000-7000-8000-000000000001",
    node: "mini",
    generation: 2,
    harness: "claude_code",
    alias: "42",
    capabilities: {
      submit: true,
      stop: false,
      set_chat_visibility: true,
      advance_chat_seen: true,
      mark_chat_unread: true,
      clear_chat_unread: true,
    },
    chat_view: makeView(),
    ...overrides,
  };
}

describe("chatViewScope and chatViewsEqual", () => {
  it("formats scope from agent, node, and generation", () => {
    expect(chatViewScope(makeAgent())).toBe("0190a000-0000-7000-8000-000000000001:mini:2");
  });

  it("compares all four view fields", () => {
    const base = makeView({ hidden: false, unread: true, seen_id: "12", manual_unread_revision: "4" });
    expect(chatViewsEqual(base, { ...base })).toBe(true);
    expect(chatViewsEqual(base, { ...base, hidden: true })).toBe(false);
    expect(chatViewsEqual(base, { ...base, unread: false })).toBe(false);
    expect(chatViewsEqual(base, { ...base, seen_id: "13" })).toBe(false);
    expect(chatViewsEqual(base, { ...base, manual_unread_revision: null })).toBe(false);
  });
});

describe("applyOptimisticChatView", () => {
  it("marks unread without fabricating manual_unread_revision", () => {
    const base = makeView({ unread: false, seen_id: "15", manual_unread_revision: null });
    expect(applyOptimisticChatView(base, { action: "mark_chat_unread" })).toEqual({
      hidden: false,
      unread: true,
      seen_id: "15",
      manual_unread_revision: null,
    });
  });

  it("clears unread and manual_unread_revision only when observed_revision matches", () => {
    const base = makeView({ unread: true, manual_unread_revision: "7" });
    expect(applyOptimisticChatView(base, { action: "clear_chat_unread", observed_revision: "7" })).toEqual({
      hidden: false,
      unread: false,
      seen_id: "10",
      manual_unread_revision: null,
    });
    expect(applyOptimisticChatView(base, { action: "clear_chat_unread", observed_revision: "6" })).toEqual({
      hidden: false,
      unread: false,
      seen_id: "10",
      manual_unread_revision: "7",
    });
  });

  it("advances seen_id monotonically using BigInt and clears auto-unread only when no manual marker exists", () => {
    const largeSeen = "9007199254740993";
    const largerSeen = "9007199254740995";
    const autoUnread = makeView({ unread: true, seen_id: largeSeen, manual_unread_revision: null });

    expect(applyOptimisticChatView(autoUnread, { action: "advance_chat_seen", up_to_id: largerSeen })).toEqual({
      hidden: false,
      unread: false,
      seen_id: largerSeen,
      manual_unread_revision: null,
    });

    expect(applyOptimisticChatView(autoUnread, { action: "advance_chat_seen", up_to_id: "9007199254740992" })).toEqual({
      hidden: false,
      unread: false,
      seen_id: largeSeen,
      manual_unread_revision: null,
    });

    const manualUnread = makeView({ unread: true, seen_id: "10", manual_unread_revision: "3" });
    expect(applyOptimisticChatView(manualUnread, { action: "advance_chat_seen", up_to_id: "20" })).toEqual({
      hidden: false,
      unread: true,
      seen_id: "20",
      manual_unread_revision: "3",
    });
  });

  it("updates chat visibility without altering unread state", () => {
    const base = makeView({ hidden: false, unread: true, manual_unread_revision: "2" });
    const hidden = applyOptimisticChatView(base, { action: "set_chat_visibility", hidden: true });
    expect(hidden).toEqual({ ...base, hidden: true });
    expect(applyOptimisticChatView(hidden, { action: "set_chat_visibility", hidden: false })).toEqual(base);
  });
});

describe("resolveOptimisticChatView", () => {
  it("uses settled confirmed state while server still reports the stale baseline", () => {
    const baseline = makeView({ unread: true, seen_id: "5" });
    const confirmed = makeView({ unread: false, seen_id: "9" });
    const settled: SettledChatViewOverride = { baseline, confirmed, remainingPolls: 2 };

    expect(resolveOptimisticChatView(baseline, settled, [])).toEqual(confirmed);
    expect(resolveOptimisticChatView(baseline, settled, [{ action: "set_chat_visibility", hidden: true }])).toEqual({
      ...confirmed,
      hidden: true,
    });
  });

  it("accepts genuinely new server state even when a settled override exists", () => {
    const baseline = makeView({ unread: true, seen_id: "5" });
    const confirmed = makeView({ unread: false, seen_id: "9" });
    const newerServer = makeView({ unread: true, seen_id: "9", manual_unread_revision: "11" });
    const settled: SettledChatViewOverride = { baseline, confirmed, remainingPolls: 2 };

    expect(resolveOptimisticChatView(newerServer, settled, [])).toEqual(newerServer);
    expect(resolveOptimisticChatView(newerServer, settled, [{ action: "set_chat_visibility", hidden: true }])).toEqual({
      ...newerServer,
      hidden: true,
    });
  });

  it("folds multiple pending changes in order", () => {
    const serverView = makeView({ hidden: false, unread: true, seen_id: "5", manual_unread_revision: "1" });
    expect(
      resolveOptimisticChatView(serverView, undefined, [
        { action: "clear_chat_unread", observed_revision: "1" },
        { action: "advance_chat_seen", up_to_id: "12" },
        { action: "set_chat_visibility", hidden: true },
      ]),
    ).toEqual({
      hidden: true,
      unread: false,
      seen_id: "12",
      manual_unread_revision: null,
    });
  });
});

describe("pruneSettledOverrides", () => {
  it("decrements matching stale overrides, drops caught-up/changed/missing entries, and expires at 1", () => {
    const agentKeep = makeAgent({
      agent: "0190a000-0000-7000-8000-000000000001",
      chat_view: makeView({ unread: true, seen_id: "5" }),
    });
    const agentCaughtUp = makeAgent({
      agent: "0190a000-0000-7000-8000-000000000002",
      chat_view: makeView({ unread: false, seen_id: "9" }),
    });
    const agentExpiring = makeAgent({
      agent: "0190a000-0000-7000-8000-000000000003",
      chat_view: makeView({ unread: false, hidden: false }),
    });
    const agentNullView = makeAgent({
      agent: "0190a000-0000-7000-8000-000000000004",
      chat_view: null,
    });
    const missingScope = "0190a000-0000-7000-8000-000000000099:mini:2";

    const overrides = new Map<string, SettledChatViewOverride>([
      [chatViewScope(agentKeep), {
        baseline: makeView({ unread: true, seen_id: "5" }),
        confirmed: makeView({ unread: false, seen_id: "9" }),
        remainingPolls: 2,
      }],
      [chatViewScope(agentCaughtUp), {
        baseline: makeView({ unread: true, seen_id: "5" }),
        confirmed: makeView({ unread: false, seen_id: "9" }),
        remainingPolls: 2,
      }],
      [chatViewScope(agentExpiring), {
        baseline: makeView({ unread: false, hidden: false }),
        confirmed: makeView({ unread: false, hidden: true }),
        remainingPolls: 1,
      }],
      [chatViewScope(agentNullView), {
        baseline: makeView(),
        confirmed: makeView({ hidden: true }),
        remainingPolls: 2,
      }],
      [missingScope, {
        baseline: makeView(),
        confirmed: makeView({ hidden: true }),
        remainingPolls: 2,
      }],
    ]);

    const pruned = pruneSettledOverrides(overrides, [
      agentKeep,
      agentCaughtUp,
      agentExpiring,
      agentNullView,
    ]);

    expect(Array.from(pruned.entries())).toEqual([
      [chatViewScope(agentKeep), {
        baseline: makeView({ unread: true, seen_id: "5" }),
        confirmed: makeView({ unread: false, seen_id: "9" }),
        remainingPolls: 1,
      }],
    ]);

    const secondPass = pruneSettledOverrides(pruned, [agentKeep]);
    expect(secondPass.size).toBe(0);
  });
});
