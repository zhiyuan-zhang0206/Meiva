// runs.ts — pure grouping / classification / definition-A timing unit tests. No DOM.

import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  formatTurnSummary,
  inboundKind,
  isSilentTimelineItem,
  summarizeTurn,
  turnSummaryEqual,
} from "./runs";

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
    payload: "",
    created_at: "2026-07-21T00:00:00Z",
    inbound_id: null,
    show_timestamp: true,
    ...extra,
  };
}
let idSeq = 1;

describe("inboundKind", () => {
  it("maps agent / human / system sources", () => {
    expect(inboundKind("agent:42")).toBe("agent");
    expect(inboundKind("external_agent:claude_code")).toBe("external_agent");
    expect(inboundKind("external_agent:codex:run-42")).toBe("external_agent");
    expect(inboundKind("user")).toBe("human");
    expect(inboundKind("system")).toBe("system");
    expect(inboundKind("system:restart")).toBe("system");
    expect(inboundKind("watcher:7")).toBe("system");
    expect(inboundKind("shell:3")).toBe("system");
    expect(inboundKind("schedule:9")).toBe("system");
    expect(inboundKind("self:update")).toBe("system");
    expect(inboundKind(null)).toBe("system");
  });
});

describe("classifyItem", () => {
  it("folds a pre-token model wait into the secondary turn without counting a completed reasoning round", () => {
    const waiting = item("reasoning", null, "5.0", { llmWaiting: true });
    expect(classifyItem(waiting)).toBe("secondary");
    const summary = summarizeTurn([waiting]);
    expect(summary.thinking).toBe(0);
    expect(summary.startedAtMs).toBeNull();
    expect(summary.endedAtMs).toBeNull();
  });

  it("agent_chat and human inbound are primary; non-user-facing agent_chat is secondary", () => {
    expect(classifyItem(item("assistant_message"))).toBe("primary");
    expect(classifyItem(item("assistant_message", null, undefined, { reply_mode: "naive", payload: "hello" }))).toBe("primary");
    expect(classifyItem(item("assistant_message", null, undefined, { reply_mode: "bridge", payload: "MEIVA_HIDE_FROM_USER\nverbatim" }))).toBe("primary");
    expect(classifyItem(item("assistant_message", null, undefined, { reply_mode: "prefix", payload: "internal" }))).toBe("secondary");
    expect(classifyItem(item("user_message", "user"))).toBe("primary");
  });

  it("agent + system inbound are secondary", () => {
    expect(classifyItem(item("system_note", "agent:5", undefined, { note_type: "peer_message" }))).toBe("secondary");
    expect(classifyItem(item("system_note", "external_agent:claude_code", undefined, { note_type: "peer_message" }))).toBe("secondary");
    expect(classifyItem(item("system_note", "system", undefined, { note_type: "platform_notice" }))).toBe("secondary");
    expect(classifyItem(item("system_note", "system:upload", undefined, { note_type: "platform_notice" }))).toBe("secondary");
    expect(classifyItem(item("system_note", "watcher:1", undefined, { note_type: "platform_notice" }))).toBe("secondary");
  });

  it("thinking / code / output / compact / system_prompt / attach are secondary", () => {
    for (const k of [
      "reasoning",
      "tool_call",
      "tool_call_output",
      "system_note",
      "system_note",
      "system_note",
      "system_note",
    ] as const) {
      expect(classifyItem(item(k))).toBe("secondary");
    }
  });

  it("the reason a turn failed is primary", () => {
    expect(classifyItem(item("system_note", "status:failed", undefined, { note_type: "platform_notice" }))).toBe("primary");
    expect(classifyItem(item("system_note", "status:interrupted", undefined, { note_type: "platform_notice" }))).toBe("secondary");
  });

  it("system markers stay secondary regardless of their renderer family", () => {
    for (const source of ["heartbeat", "memory", "lifecycle_terminate", "background_task", "scheduled_wake", null, "future_source"]) {
      expect(classifyItem(item("system_note", source))).toBe("secondary");
    }
  });
});

describe("summarizeTurn / formatTurnSummary", () => {
  it("counts action items (thinking/code/output) — the specific metrics shown in the header", () => {
    const run = [
      item("reasoning"),
      item("tool_call"),
      item("tool_call_output"),
      item("reasoning"),
      item("system_note", "agent:2", undefined, { note_type: "peer_message" }),
      item("system_note", "heartbeat"),
    ];
    const s = summarizeTurn(run);
    expect(s.total).toBe(6);
    expect(s.thinking).toBe(2);
    expect(s.code).toBe(1);
    expect(s.output).toBe(1);
    expect(formatTurnSummary(s)).toBe("2 turns · 1 system note · 1 agent message");
  });

  it("collapses action items into one work-rounds count", () => {
    const s = summarizeTurn([
      item("tool_call"),
      item("tool_call"),
      item("tool_call_output"),
    ]);
    expect(s.thinking).toBe(0);
    expect(s.code).toBe(2);
    expect(s.output).toBe(1);
    expect(s.turns).toBe(2);
    expect(formatTurnSummary(s)).toBe("2 turns");
  });

  it("a turn with no actions still summarizes every member (never an empty header)", () => {
    const s = summarizeTurn([
      item("system_note", "agent:1", undefined, { note_type: "peer_message" }),
      item("system_note", "heartbeat"),
    ]);
    expect(s.thinking).toBe(0);
    expect(s.code).toBe(0);
    expect(s.output).toBe(0);
    expect(formatTurnSummary(s)).toBe("1 system note · 1 agent message");
  });

  it("never labels the system prompt — the compact summary label stays", () => {
    const s = summarizeTurn([
      item("system_note", "compact", undefined, { note_type: "compact_summary", note_harness: "meiva" }),
    ]);
    const line = formatTurnSummary(s);
    expect(line).not.toContain("system prompt");
    expect(line).toBe("compact summary");
  });

  it("a turn with only thinking shows the rounds count", () => {
    const s = summarizeTurn([
      item("reasoning"),
      item("reasoning"),
      item("reasoning"),
    ]);
    expect(formatTurnSummary(s)).toBe("3 turns");
  });
});

describe("summarizeTurn — server-timestamp definition A", () => {
  const t0 = Date.parse("2026-12-04T05:00:00.000Z");
  const iso = (offsetMs: number) => new Date(t0 + offsetMs).toISOString();

  it("takes first item started_at and last item ended_at directly", () => {
    const run = [
      item("reasoning", null, "1.0", { started_at: iso(0), ended_at: iso(8_000) }),
      item("tool_call", null, "1.1", { started_at: iso(8_000), ended_at: iso(11_000) }),
      item("tool_call_output", null, "2.0", { started_at: iso(11_000), ended_at: iso(45_000) }),
      item("reasoning", null, "3.0", { started_at: iso(45_000), ended_at: iso(55_000) }),
    ];
    const s = summarizeTurn(run);
    expect(s.startedAtMs).toBe(t0);
    expect(s.endedAtMs).toBe(t0 + 55_000);
  });

  it("spans across multiple turns without visible replies as continuous wall-clock time (including waiting)", () => {
    const MIN = 60_000;
    const run = [
      item("tool_call", "Bash", "h10.0", { started_at: iso(0), ended_at: iso(1 * MIN) }),
      item("tool_call_output", null, "h20.0", { started_at: iso(1 * MIN), ended_at: iso(10 * MIN) }),
      item("assistant_message", null, "h25.0", { reply_mode: "prefix", started_at: iso(10 * MIN), ended_at: iso(10 * MIN) }),
      item("user_message", "agent:211", "h30.0", { started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      item("tool_call", "Bash", "h40.0", { started_at: iso(70 * MIN), ended_at: iso(71 * MIN) }),
      item("tool_call_output", null, "h50.0", { started_at: iso(71 * MIN), ended_at: iso(80 * MIN) }),
    ];
    const s = summarizeTurn(run);
    expect(s.startedAtMs).toBe(t0);
    expect(s.endedAtMs).toBe(t0 + 80 * MIN);
  });

  it("uses the latest known server timestamp when the last item has no ended_at", () => {
    const run = [
      item("reasoning", null, "1.0", { started_at: iso(0), ended_at: iso(4_000) }),
      item("tool_call_output", null, "2.0", { started_at: iso(5_000), ended_at: null }),
    ];
    const s = summarizeTurn(run);
    expect(s.startedAtMs).toBe(t0);
    expect(s.endedAtMs).toBe(t0 + 5_000);

    const singleOpen = [
      item("reasoning", null, "3.0", { started_at: iso(2_000), ended_at: null }),
    ];
    const s2 = summarizeTurn(singleOpen);
    expect(s2.startedAtMs).toBe(t0 + 2_000);
    expect(s2.endedAtMs).toBe(t0 + 2_000);
  });

  it("handles historical rows with null started_at/ended_at cleanly", () => {
    const allUntimed = [
      item("reasoning", null, "1.0", { started_at: null, ended_at: null }),
      item("tool_call_output", null, "2.0", { started_at: null, ended_at: null }),
    ];
    expect(summarizeTurn(allUntimed)).toMatchObject({ startedAtMs: null, endedAtMs: null });

    const mixed = [
      item("reasoning", null, "1.0", { started_at: null, ended_at: null }),
      item("tool_call", null, "2.0", { started_at: iso(1_000), ended_at: iso(4_000) }),
      item("tool_call_output", null, "3.0", { started_at: null, ended_at: null }),
    ];
    expect(summarizeTurn(mixed)).toMatchObject({ startedAtMs: t0 + 1_000, endedAtMs: t0 + 4_000 });
  });

  it("ignores standing context items and ephemeral error markers when locating block boundaries", () => {
    const run = [
      item("system_note", null, "0.0", { started_at: iso(-3_600_000), ended_at: iso(-3_600_000), show_timestamp: false }),
      item("system_note", "agent_id", "0.1", { started_at: iso(-3_500_000), ended_at: iso(-3_500_000), show_timestamp: false }),
      item("reasoning", null, "1.0", { started_at: iso(0), ended_at: iso(4_000) }),
      item("tool_call", "Bash", "1.1", { started_at: iso(4_000), ended_at: iso(9_000) }),
      item("system_note", null, "_marker.2026-12-04T05:00:12.000Z", { payload: "error:transient", show_timestamp: true }),
    ];
    const s = summarizeTurn(run);
    expect(s.startedAtMs).toBe(t0);
    expect(s.endedAtMs).toBe(t0 + 9_000);
  });

  it("does not count the idle gap after a harness switch as work", () => {
    const HOUR = 3_600_000;
    const run = [
      item("system_note", "harness_switch", "e1.sw", {
        payload: "Switched harness: antigravity -> claude_code (claude-sonnet-5-5)",
        started_at: iso(-22 * HOUR),
        ended_at: iso(-22 * HOUR),
      }),
      item("reasoning", null, "e1.1.0", { started_at: iso(0), ended_at: iso(3_000) }),
      item("tool_call", "Bash", "e1.1.1", { started_at: iso(3_000), ended_at: iso(3_300) }),
      item("tool_call_output", null, "e1.1.2", { started_at: iso(3_300), ended_at: iso(4_000) }),
    ];
    const s = summarizeTurn(run);
    expect(s.startedAtMs).toBe(t0);
    expect(s.endedAtMs).toBe(t0 + 4_000);
    expect(s.systemNotes).toBe(1);
  });

  it("never falls back to created_at when started_at / ended_at are absent", () => {
    const legacy = [
      item("reasoning", null, "1.0", { created_at: iso(5_000) }),
      item("tool_call_output", null, "2.0", { created_at: iso(10_000) }),
    ];
    const s = summarizeTurn(legacy);
    expect(s.startedAtMs).toBeNull();
    expect(s.endedAtMs).toBeNull();

    const hostTurn = { id: "host-legacy", active: false, startedAt: null, endedAt: null };
    const legacyHost = [
      item("tool_call", null, "3.0", { created_at: iso(5_000), hostWorkTurn: hostTurn }),
      item("tool_call_output", null, "4.0", { created_at: iso(10_000), hostWorkTurn: hostTurn }),
    ];
    const sHost = summarizeTurn(legacyHost);
    expect(sHost.startedAtMs).toBeNull();
    expect(sHost.endedAtMs).toBeNull();
  });

  it("detects timing changes in turnSummaryEqual", () => {
    const a = summarizeTurn([item("reasoning", null, "1.0", { started_at: iso(0), ended_at: iso(2_000) })]);
    const b = summarizeTurn([item("reasoning", null, "1.0", { started_at: iso(0), ended_at: iso(3_000) })]);
    expect(turnSummaryEqual(a, a)).toBe(true);
    expect(turnSummaryEqual(a, b)).toBe(false);
  });
});

describe("summarizeTurn — system markers", () => {
  it("counts compact summaries, memories and other notes apart", () => {
    const summary = summarizeTurn([
      item("system_note", null, undefined, { note_type: "platform_notice", show_timestamp: false }),
      item("system_note", "compact", undefined, { note_type: "compact_summary", note_harness: "meiva" }),
      item("system_note", "compact", undefined, { note_type: "compact_request", note_harness: "meiva" }),
      item("system_note", "memory"),
      item("system_note", "harness_switch", "e1.sw"),
    ]);
    expect(formatTurnSummary(summary)).toBe("2 compact summaries · 1 memory · 2 system notes");
  });
});

describe("isSilentTimelineItem", () => {
  it("gives an item of a kind this build does not know no place in a turn", () => {
    const unknown = item("assistant_message", null, "9.0", {
      kind: "from_a_newer_backend" as BackendTimelineItem["kind"],
    });
    expect(isSilentTimelineItem(unknown)).toBe(true);
  });
});
