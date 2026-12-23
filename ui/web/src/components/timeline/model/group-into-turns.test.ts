import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  formatTurnSummary,
  groupIntoTurns,
  summarizeTurn,
  type TimelineGroup,
} from "./runs";

let idSeq = 1;
function item(
  kind: BackendTimelineItem["kind"],
  source: string | null = null,
  id = `${idSeq++}.0`,
  extra: Partial<BackendTimelineItem> = {},
): BackendTimelineItem {
  return {
    item_id: id,
    kind,
    source,
    payload: kind === "assistant_message" ? "reply" : "",
    created_at: "2026-07-21T00:00:00Z",
    inbound_id: null,
    show_timestamp: true,
    ...extra,
  };
}

function kinds(groups: TimelineGroup[]): string[] {
  return groups.map((g) =>
    g.kind === "turn" ? `turn(${g.items.length}@${g.startIndex})` : `single(${g.item.kind}@${g.index})`,
  );
}

describe("groupIntoTurns", () => {
  it("collapseTurns off → every item is its own single group", () => {
    const items = [item("reasoning"), item("tool_call"), item("assistant_message")];
    const groups = groupIntoTurns(items, { collapseTurns: false, liveIndex: null });
    expect(groups.every((g) => g.kind === "single")).toBe(true);
    expect(groups).toHaveLength(3);
  });

  it("an item of a kind this build does not know takes no place in a group", () => {
    const unknown = item("assistant_message", null, "9.0", {
      kind: "from_a_newer_backend" as BackendTimelineItem["kind"],
    });
    const items = [item("reasoning"), unknown, item("tool_call")];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(groups.flatMap((g) => (g.kind === "turn" ? g.items : [g.item]))).not.toContain(unknown);
  });

  it("folds a stretch of secondary items between two primary replies", () => {
    const items = [
      item("assistant_message"),
      item("reasoning"),
      item("tool_call"),
      item("tool_call_output"),
      item("assistant_message"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["single(assistant_message@0)", "turn(3@1)", "single(assistant_message@4)"]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(3);
    expect(turn.startIndex).toBe(1);
  });

  it("a lone secondary item becomes a turn block (always collapsible)", () => {
    const items = [item("assistant_message"), item("system_note", "agent:9", undefined, { note_type: "peer_message" }), item("assistant_message")];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(assistant_message@0)",
      "turn(1@1)",
      "single(assistant_message@2)",
    ]);
  });

  it("untagged markers remain inside the adjacent work", () => {
    const items = [
      item("reasoning"),
      item("tool_call"),
      item("system_note", null),
      item("reasoning"),
      item("tool_call_output"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(5@0)"]);
  });

  it("human inbound breaks a turn", () => {
    const items = [
      item("reasoning"),
      item("tool_call"),
      item("user_message", "user"),
      item("reasoning"),
      item("tool_call"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(2@0)", "single(user_message@2)", "turn(2@3)"]);
  });

  it("streaming secondary items are always groupable — no peeling", () => {
    const items = [
      item("reasoning"),
      item("tool_call"),
      item("tool_call_output"),
      item("reasoning"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: 3 });
    expect(kinds(groups)).toEqual(["turn(4@0)"]);
  });

  it("a single streaming secondary item becomes a turn block immediately", () => {
    const items = [
      item("assistant_message"),
      item("reasoning"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: 1 });
    expect(kinds(groups)).toEqual([
      "single(assistant_message@0)",
      "turn(1@1)",
    ]);
  });

  it("initial context items fold into a turn — system prompt and memories go into first detail block", () => {
    const items = [
      item("system_note", null, undefined, { note_type: "platform_notice", show_timestamp: false }),
      item("system_note", "compact", undefined, { note_type: "compact_summary", note_harness: "meiva" }),
      item("system_note", "compact", undefined, { note_type: "compact_request", note_harness: "meiva" }),
      item("system_note", "memory"),
      item("system_note", "heartbeat"),
      item("system_note", "agent_id"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(6@0)"]);
    const turn = groups[0];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(6);
    expect(formatTurnSummary(turn.summary)).toBe("2 compact summaries · 1 memory · 3 system notes");
  });

  it("context-only items after real content fold normally (e.g. restart lifecycle marker + new system prompt)", () => {
    const items = [
      item("assistant_message"),
      item("system_note", "lifecycle_restart"),
      item("system_note", null, undefined, { note_type: "platform_notice", show_timestamp: false }),
      item("system_note", "memory"),
      item("system_note", "agent_memory"),
      item("assistant_message"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(assistant_message@0)",
      "turn(4@1)",
      "single(assistant_message@5)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.thinking).toBe(0);
    expect(turn.summary.code).toBe(0);
    expect(turn.summary.output).toBe(0);
    expect(formatTurnSummary(turn.summary)).toBe("2 memories · 2 system notes");
  });

  it("context items mixed with agent actions before first primary — all fold together", () => {
    const items = [
      item("system_note"),
      item("system_note", "memory"),
      item("reasoning"),
      item("tool_call"),
      item("tool_call_output"),
      item("assistant_message"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "turn(5@0)",
      "single(assistant_message@5)",
    ]);
    const turn = groups[0];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(5);
  });

  it("attach items fold into the turn's details block (user ruling 2026-08-30)", () => {
    const items = [
      item("assistant_message"),
      item("tool_call"),
      item("tool_call_output"),
      item("system_note"),
      item("assistant_message"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(assistant_message@0)",
      "turn(3@1)",
      "single(assistant_message@4)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(formatTurnSummary(turn.summary)).toBe("1 turn · 1 system note");
  });

  it("folds consecutive non-human wakes and non-user-facing agent_chat into one contiguous turn until user-facing reply", () => {
    const items = [
      item("user_message", "user"),
      item("system_note", "agent:10", undefined, { note_type: "peer_message" }),
      item("reasoning"),
      item("assistant_message", null, undefined, { reply_mode: "prefix", payload: "internal ack" }),
      item("system_note", "agent:11", undefined, { note_type: "peer_message" }),
      item("assistant_message", null, undefined, { reply_mode: "prefix", payload: "still internal" }),
      item("assistant_message", null, undefined, { reply_mode: "naive", payload: "All workers done." }),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(user_message@0)",
      "turn(5@1)",
      "single(assistant_message@6)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.agentMessages).toBe(2);
    expect(turn.summary.systemNotes).toBe(2);
    expect(formatTurnSummary(turn.summary)).toBe("1 turn · 2 system notes · 2 agent messages");
  });

  it("summarizeTurn records the first item's started_at and last item's ended_at across tools", () => {
    const items = [
      { ...item("tool_call"), item_id: "6.0", started_at: "2026-11-21T10:00:00.000Z", ended_at: "2026-11-21T10:00:00.010Z" },
      { ...item("tool_call_output"), item_id: "7.0", payload: "", started_at: "2026-11-21T10:00:01.000Z", ended_at: null },
      { ...item("tool_call"), item_id: "8.0", started_at: "2026-11-21T10:00:02.000Z", ended_at: "2026-11-21T10:00:02.005Z" },
      { ...item("tool_call_output"), item_id: "9.0", payload: "usage", started_at: "2026-11-21T10:00:02.005Z", ended_at: "2026-11-21T10:00:03.000Z" },
    ];
    const summary = summarizeTurn(items);
    expect(summary.startedAtMs).toBe(Date.parse("2026-11-21T10:00:00.000Z"));
    expect(summary.endedAtMs).toBe(Date.parse("2026-11-21T10:00:03.000Z"));
  });

  it("skips ephemeral machinery markers and [files] companions without splitting turns", () => {
    const items = [
      item("reasoning"),
      item("system_note", null, undefined, { payload: "compact_done" }),
      item("system_note", null, undefined, { payload: "cancelled" }),
      item("system_note", null, undefined, { payload: "compact_request:now" }),
      item("user_message", "user", undefined, { payload: "[files]" }),
      item("tool_call"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(2@0)"]);
  });

  // meiva:note
  // A note marker is content the agent read, so it stays inside the work block
  // instead of being filtered out.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
  it("keeps a note marker inside the work block", () => {
    const items = [
      item("reasoning"),
      item("system_note", "non_human_wake", undefined, { payload: "Non-human wake: ..." }),
      item("system_note", "reply_visibility", undefined, { payload: "reply target: user" }),
      item("tool_call"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(4@0)"]);
  });

  it("keeps non-user-facing agent chat in the work block even when it is the latest output", () => {
    const trailingInternal = [
      item("user_message", "user", "1.0", { payload: "deploy" }),
      item("system_note", "agent:10", "2.0", { note_type: "peer_message", payload: "done" }),
      item("assistant_message", null, "3.0", { reply_mode: "prefix", payload: "internal ack" }),
      item("system_note", "agent:11", "4.0", { note_type: "peer_message", payload: "all green" }),
      item("assistant_message", null, "5.0", { reply_mode: "prefix", payload: "Release shipped." }),
      item("reasoning", null, "6.0", { payload: "post-check" }),
    ];
    expect(kinds(groupIntoTurns(trailingInternal, { collapseTurns: true, liveIndex: null }))).toEqual([
      "single(user_message@0)",
      "turn(5@1)",
    ]);

    const superseded = [
      ...trailingInternal,
      item("assistant_message", null, "7.0", { reply_mode: "prefix", payload: "Cleanup finished." }),
    ];
    expect(kinds(groupIntoTurns(superseded, { collapseTurns: true, liveIndex: null }))).toEqual([
      "single(user_message@0)",
      "turn(6@1)",
    ]);
  });

  it("withholds a partially streamed display header fragment instead of rendering a primary reply", () => {
    const partialHeader = [
      item("assistant_message", null, "1.0", { reply_mode: "prefix", payload: "Earlier note" }),
      item("reasoning", null, "2.0", { payload: "thinking" }),
      item("assistant_message", null, "2.1", {
        reply_mode: "prefix",
        payload: "MEIVA_DISPLAY",
        rawChatPayload: "MEIVA_DISPLAY",
      }),
    ];
    expect(kinds(groupIntoTurns(partialHeader, { collapseTurns: true, liveIndex: 2 }))).toEqual([
      "turn(2@0)",
    ]);
  });
});

describe("groupIntoTurns across a harness switch", () => {
  it("keeps the switch block inside the work block, beside thinking and tool rows", () => {
    const items = [
      item("user_message", "user", "e0.1.0"),
      item("reasoning", null, "e0.2.0"),
      item("tool_call", null, "e0.2.1"),
      item("system_note", "harness_switch", "e1.sw"),
      item("reasoning", null, "40.0"),
      item("assistant_message", null, "41.0"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["single(user_message@0)", "turn(4@1)", "single(assistant_message@5)"]);
    const turn = groups[1];
    expect(turn.kind === "turn" && turn.items.map((it) => it.item_id)).toEqual(["e0.2.0", "e0.2.1", "e1.sw", "40.0"]);
  });

  it("counts the switch block as a system note", () => {
    const summary = summarizeTurn([item("system_note", "harness_switch", "e1.sw")]);
    expect(summary.systemNotes).toBe(1);
    expect(formatTurnSummary(summary)).toBe("1 system note");
  });
});
