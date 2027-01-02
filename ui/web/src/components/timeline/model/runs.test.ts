// runs.ts — pure grouping / classification unit tests. No DOM.

import { describe, expect, it } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import {
  classifyItem,
  inboundKind,
  summarizeTurn,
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
  it("agent_chat and human inbound are primary; non-user-facing agent_chat is secondary", () => {
    expect(classifyItem(item("assistant_message"))).toBe("primary");
    expect(classifyItem(item("assistant_message", null, undefined, { reply_mode: "naive", payload: "hello" }))).toBe("primary");
    expect(classifyItem(item("assistant_message", null, undefined, { reply_mode: "bridge", payload: "MEIVA_HIDE_FROM_USER\ninternal" }))).toBe("secondary");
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

  it("the user's answer to a question is primary", () => {
    expect(classifyItem(item("system_note", "reply", undefined, { note_type: "question_answer" }))).toBe("primary");
  });

  it("the reason a turn failed is primary", () => {
    expect(classifyItem(item("system_note", "status:failed", undefined, { note_type: "platform_notice" }))).toBe("primary");
    expect(classifyItem(item("system_note", "status:interrupted", undefined, { note_type: "platform_notice" }))).toBe("secondary");
  });
});

describe("summarizeTurn", () => {
  it.each(["reasoning", "tool_call", "tool_call_output"] as const)(
    "treats a %s item as work even when it is the only work item",
    (kind) => {
      expect(summarizeTurn([item(kind)])).toEqual({ hasWork: true, sdkCalls: [] });
    },
  );

  it("treats a hidden reply and system notes as context", () => {
    const context = [
      item("assistant_message", null, undefined, {
        reply_mode: "bridge",
        payload: "MEIVA_HIDE_FROM_USER\nInternal reply",
      }),
      item("system_note", "agent:2", undefined, { note_type: "peer_message" }),
      item("system_note", "heartbeat"),
    ];
    expect(summarizeTurn(context)).toEqual({ hasWork: false, sdkCalls: [] });
  });

  it("aggregates recorded SDK calls across tools and orders the chips", () => {
    const work = [
      item("tool_call", null, undefined, {
        sdk_calls: [{ method: "shell.run", count: 5 }, { method: "files.read", count: 1 }],
      }),
      item("tool_call", null, undefined, {
        sdk_calls: [{ method: "files.write", count: 2 }, { method: "files.read", count: 2 }],
      }),
    ];
    expect(summarizeTurn(work)).toEqual({
      hasWork: true,
      sdkCalls: [
        { method: "files.read", count: 3 },
        { method: "files.write", count: 2 },
        { method: "shell.run", count: 5 },
      ],
    });
  });
});
