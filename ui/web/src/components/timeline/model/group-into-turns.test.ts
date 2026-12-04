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
    payload: kind === "agent_chat" ? "reply" : "",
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
    const items = [item("agent_reasoning"), item("agent_code"), item("agent_chat")];
    const groups = groupIntoTurns(items, { collapseTurns: false, liveIndex: null });
    expect(groups.every((g) => g.kind === "single")).toBe(true);
    expect(groups).toHaveLength(3);
  });

  it("an item of a kind this build does not know takes no place in a group", () => {
    const unknown = item("agent_chat", null, "9.0", {
      kind: "from_a_newer_backend" as BackendTimelineItem["kind"],
    });
    const items = [item("agent_reasoning"), unknown, item("agent_code")];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(groups.flatMap((g) => (g.kind === "turn" ? g.items : [g.item]))).not.toContain(unknown);
  });

  it("folds a stretch of secondary items between two primary replies", () => {
    const items = [
      item("agent_chat"),
      item("agent_reasoning"),
      item("agent_code"),
      item("code_output"),
      item("agent_chat"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["single(agent_chat@0)", "turn(3@1)", "single(agent_chat@4)"]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(3);
    expect(turn.startIndex).toBe(1);
  });

  it("a lone secondary item becomes a turn block (always collapsible)", () => {
    const items = [item("agent_chat"), item("inbound_chat", "agent:9"), item("agent_chat")];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(agent_chat@0)",
      "turn(1@1)",
      "single(agent_chat@2)",
    ]);
  });

  it("untagged markers remain inside the adjacent work", () => {
    const items = [
      item("agent_reasoning"),
      item("agent_code"),
      item("system_marker", null),
      item("agent_reasoning"),
      item("code_output"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(5@0)"]);
  });

  it("human inbound breaks a turn", () => {
    const items = [
      item("agent_reasoning"),
      item("agent_code"),
      item("inbound_chat", "user"),
      item("agent_reasoning"),
      item("agent_code"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(2@0)", "single(inbound_chat@2)", "turn(2@3)"]);
  });

  it("streaming secondary items are always groupable — no peeling", () => {
    const items = [
      item("agent_reasoning"),
      item("agent_code"),
      item("code_output"),
      item("agent_reasoning"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: 3 });
    expect(kinds(groups)).toEqual(["turn(4@0)"]);
  });

  it("a single streaming secondary item becomes a turn block immediately", () => {
    const items = [
      item("agent_chat"),
      item("agent_reasoning"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: 1 });
    expect(kinds(groups)).toEqual([
      "single(agent_chat@0)",
      "turn(1@1)",
    ]);
  });

  it("initial context items fold into a turn — system prompt and memories go into first detail block", () => {
    const items = [
      item("system_prompt"),
      item("inbound_compact_summary"),
      item("inbound_compact_request"),
      item("system_marker", "memory"),
      item("system_marker", "heartbeat"),
      item("system_marker", "agent_id"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(6@0)"]);
    const turn = groups[0];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(6);
    expect(formatTurnSummary(turn.summary)).toBe("2 compact summaries · 1 memory · 2 system notes");
  });

  it("context-only items after real content fold normally (e.g. restart lifecycle marker + new system prompt)", () => {
    const items = [
      item("agent_chat"),
      item("system_marker", "lifecycle_restart"),
      item("system_prompt"),
      item("system_marker", "memory"),
      item("system_marker", "agent_memory"),
      item("agent_chat"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(agent_chat@0)",
      "turn(4@1)",
      "single(agent_chat@5)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.thinking).toBe(0);
    expect(turn.summary.code).toBe(0);
    expect(turn.summary.output).toBe(0);
    expect(formatTurnSummary(turn.summary)).toBe("2 memories · 1 system note");
  });

  it("context items mixed with agent actions before first primary — all fold together", () => {
    const items = [
      item("system_prompt"),
      item("system_marker", "memory"),
      item("agent_reasoning"),
      item("agent_code"),
      item("code_output"),
      item("agent_chat"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "turn(5@0)",
      "single(agent_chat@5)",
    ]);
    const turn = groups[0];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.total).toBe(5);
  });

  it("attach items fold into the turn's details block (user ruling 2026-08-30)", () => {
    const items = [
      item("agent_chat"),
      item("agent_code"),
      item("code_output"),
      item("attach"),
      item("agent_chat"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(agent_chat@0)",
      "turn(3@1)",
      "single(agent_chat@4)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(formatTurnSummary(turn.summary)).toBe("1 turn · 1 system note");
  });

  it("folds consecutive non-human wakes and non-user-facing agent_chat into one contiguous turn until user-facing reply", () => {
    const items = [
      item("inbound_chat", "user"),
      item("inbound_chat", "agent:10"),
      item("agent_reasoning"),
      item("agent_chat", null, undefined, { user_facing: false, payload: "internal ack" }),
      item("inbound_chat", "agent:11"),
      item("agent_chat", null, undefined, { user_facing: false, payload: "still internal" }),
      item("agent_chat", null, undefined, { user_facing: true, payload: "All workers done." }),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual([
      "single(inbound_chat@0)",
      "turn(5@1)",
      "single(agent_chat@6)",
    ]);
    const turn = groups[1];
    if (turn.kind !== "turn") throw new Error("expected turn");
    expect(turn.summary.agentMessages).toBe(2);
    expect(turn.summary.systemNotes).toBe(2);
    expect(formatTurnSummary(turn.summary)).toBe("1 turn · 2 system notes · 2 agent messages");
  });

  it("summarizeTurn records the first item's started_at and last item's ended_at across tools", () => {
    const items = [
      { ...item("agent_code"), item_id: "6.0", started_at: "2026-11-21T10:00:00.000Z", ended_at: "2026-11-21T10:00:00.010Z" },
      { ...item("code_output"), item_id: "7.0", payload: "", started_at: "2026-11-21T10:00:01.000Z", ended_at: null },
      { ...item("agent_code"), item_id: "8.0", started_at: "2026-11-21T10:00:02.000Z", ended_at: "2026-11-21T10:00:02.005Z" },
      { ...item("code_output"), item_id: "9.0", payload: "usage", started_at: "2026-11-21T10:00:02.005Z", ended_at: "2026-11-21T10:00:03.000Z" },
    ];
    const summary = summarizeTurn(items);
    expect(summary.startedAtMs).toBe(Date.parse("2026-11-21T10:00:00.000Z"));
    expect(summary.endedAtMs).toBe(Date.parse("2026-11-21T10:00:03.000Z"));
  });

  it("skips ephemeral machinery markers and [files] companions without splitting turns", () => {
    const items = [
      item("agent_reasoning"),
      item("system_marker", null, undefined, { payload: "compact_done" }),
      item("system_marker", null, undefined, { payload: "cancelled" }),
      item("system_marker", null, undefined, { payload: "compact_request:now" }),
      item("inbound_chat", "user", undefined, { payload: "[files]" }),
      item("agent_code"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(2@0)"]);
  });

  // meiva:note
  // A note marker is content the agent read, so it stays inside the work block
  // instead of being filtered out (user ruling 2026-11-09).
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/markers.md
  it("keeps a note marker inside the work block", () => {
    const items = [
      item("agent_reasoning"),
      item("system_marker", "non_human_wake", undefined, { payload: "Non-human wake: ..." }),
      item("system_marker", "reply_visibility", undefined, { payload: "reply target: user" }),
      item("agent_code"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["turn(4@0)"]);
  });

  it("keeps non-user-facing agent chat in the work block even when it is the latest output", () => {
    const trailingInternal = [
      item("inbound_chat", "user", "1.0", { payload: "deploy" }),
      item("inbound_chat", "agent:10", "2.0", { payload: "done" }),
      item("agent_chat", null, "3.0", { user_facing: false, payload: "internal ack" }),
      item("inbound_chat", "agent:11", "4.0", { payload: "all green" }),
      item("agent_chat", null, "5.0", { user_facing: false, payload: "Release shipped." }),
      item("agent_reasoning", null, "6.0", { payload: "post-check" }),
    ];
    expect(kinds(groupIntoTurns(trailingInternal, { collapseTurns: true, liveIndex: null }))).toEqual([
      "single(inbound_chat@0)",
      "turn(5@1)",
    ]);

    const superseded = [
      ...trailingInternal,
      item("agent_chat", null, "7.0", { user_facing: false, payload: "Cleanup finished." }),
    ];
    expect(kinds(groupIntoTurns(superseded, { collapseTurns: true, liveIndex: null }))).toEqual([
      "single(inbound_chat@0)",
      "turn(6@1)",
    ]);
  });

  it("keeps a partially streamed display header in the work block", () => {
    const partialHeader = [
      item("agent_chat", null, "1.0", { user_facing: false, payload: "Earlier note" }),
      item("agent_reasoning", null, "2.0", { payload: "thinking" }),
      item("agent_chat", null, "2.1", {
        user_facing: false,
        payload: "MEIVA_DISPLAY",
        rawChatPayload: "MEIVA_DISPLAY",
        explicitVisibility: true,
      }),
    ];
    expect(kinds(groupIntoTurns(partialHeader, { collapseTurns: true, liveIndex: 2 }))).toEqual([
      "turn(3@0)",
    ]);
  });
});

describe("groupIntoTurns across a harness switch", () => {
  it("keeps the switch block inside the work block, beside thinking and tool rows", () => {
    const items = [
      item("inbound_chat", "user", "e0.1.0"),
      item("agent_reasoning", null, "e0.2.0"),
      item("agent_code", null, "e0.2.1"),
      item("system_marker", "harness_switch", "e1.sw"),
      item("agent_reasoning", null, "40.0"),
      item("agent_chat", null, "41.0"),
    ];
    const groups = groupIntoTurns(items, { collapseTurns: true, liveIndex: null });
    expect(kinds(groups)).toEqual(["single(inbound_chat@0)", "turn(4@1)", "single(agent_chat@5)"]);
    const turn = groups[1];
    expect(turn.kind === "turn" && turn.items.map((it) => it.item_id)).toEqual(["e0.2.0", "e0.2.1", "e1.sw", "40.0"]);
  });

  it("counts the switch block as a system note", () => {
    const summary = summarizeTurn([item("system_marker", "harness_switch", "e1.sw")]);
    expect(summary.systemNotes).toBe(1);
    expect(formatTurnSummary(summary)).toBe("1 system note");
  });
});
