// meiva:note
// Pure turn-collapse classification, summary aggregation, and grouping for the
// conversation timeline. classifyItem splits primary user-readable messages from
// secondary work/context items (including pre-token llmWaiting thinking items
// and system markers); segments.ts folds maximal runs of adjacent
// secondary items into collapsible TurnBlocks.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isEphemeralMarkerId } from "@/lib/fold";
import { AGENT_PREFIX, EXTERNAL_AGENT_PREFIX } from "@/lib/format/inbound-source";
import { orderSdkCalls, type SdkCall } from "@/lib/format/item-summary";
import { repairStreamingMarkdown } from "@/lib/markdown/streaming-repair";

import { classifyMarker, FAILURE_SOURCE, HARNESS_SWITCH_SOURCE, isSilentMarker } from "./marker-classify";
import { parseServerTimestampMs } from "./reasoning-clock";
import { classifyAssistantReply, displayPayloadFor } from "./visibility";

// meiva:note
// Mirrors base/agents/messages/envelope.py sender classes: agent:*, external_agent:*,
// human (user), and system wake-ups/notices.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
export function inboundKind(source: string | null): "human" | "agent" | "external_agent" | "system" {
  const s = source ?? "";
  if (s.startsWith(AGENT_PREFIX)) return "agent";
  if (s.startsWith(EXTERNAL_AGENT_PREFIX)) return "external_agent";
  if (s === "user") return "human";
  return "system";
}

export type ItemClass = "primary" | "secondary" | "bare";

// meiva:note
// The item kinds this build renders. A kind outside it comes from a backend newer than the loaded
// page; such an item renders nothing and takes no place in a turn, so a stale page shows no empty
// row where the new kind sits.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
const RENDERED_KINDS: Record<BackendTimelineItem["kind"], true> = {
  user_message: true,
  assistant_message: true,
  reasoning: true,
  tool_call: true,
  tool_call_output: true,
  system_note: true,
};

export function isRenderedKind(kind: string): boolean {
  return Object.hasOwn(RENDERED_KINDS, kind);
}

// meiva:note
// Items that intentionally render no visible DOM: an item of a kind this build does not know, and the ephemeral bookkeeping
// markers (`compact_done`, `cancelled`, `status:Cancellation requested.`,
// `compact_request:*`) and the companion
// `[files]` placeholder after `system:upload`. Skipping them during turn
// grouping prevents invisible items from splitting adjacent TurnBlocks or
// mounting empty vertical padding gaps. NoteTag markers are NOT here - every
// note the agent read now renders.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
const MARKDOWN_SYNTAX_OR_SPACE = /^[\s#*_~`>|+=-]*$/u;
const FENCE_OPEN_ONLY = /^\s*(?:`{3,}|~{3,})[^\n]*\n?\s*$/u;

export type MarkdownMetadataClassifier = (content: string) => boolean;

export function hasDrawableReplyText(
  item: BackendTimelineItem, isMetadataOnly?: MarkdownMetadataClassifier,
): boolean {
  const text = displayPayloadFor(item);
  if (isMetadataOnly?.(text)) return false;
  const streaming = Boolean(item.partial);
  if (!streaming) return text.trim().length > 0;
  if (MARKDOWN_SYNTAX_OR_SPACE.test(text) || FENCE_OPEN_ONLY.test(text)) return false;
  const repaired = repairStreamingMarkdown(text);
  return !MARKDOWN_SYNTAX_OR_SPACE.test(repaired) && !FENCE_OPEN_ONLY.test(repaired);
}

export function isSilentTimelineItem(
  item: BackendTimelineItem, isMetadataOnly?: MarkdownMetadataClassifier,
): boolean {
  if (!isRenderedKind(item.kind)) return true;
  if (
    item.kind === "system_note" &&
    (!item.note_type || item.note_type === "platform_notice") &&
    isSilentMarker(item.source, item.payload)
  ) {
    return true;
  }
  if (
    item.kind === "assistant_message" && !item.files?.length && !item.images?.length &&
    !hasDrawableReplyText(item, isMetadataOnly)
  ) return true;
  if (
    item.kind === "user_message" &&
    !item.files?.length &&
    !item.images?.length &&
    item.payload === "[files]"
  ) {
    return true;
  }
  return false;
}

export function classifyItem(item: BackendTimelineItem): ItemClass {
  switch (item.kind) {
    case "assistant_message":
      return classifyAssistantReply(item).userFacing ? "primary" : "secondary";
    case "user_message":
      return "primary";
    case "reasoning":
    case "tool_call":
    case "tool_call_output":
      return "secondary";
    case "system_note":
      return item.source === FAILURE_SOURCE ? "primary" : "secondary";
  }
  const _exhaustive: never = item.kind;
  console.warn("[timeline] classifyItem: unknown item kind", _exhaustive);
  return "bare";
}

export interface TurnSummary {
  readonly thinking: number;
  readonly code: number;
  readonly output: number;
  readonly turns: number;
  readonly systemPrompts: number;
  readonly compactSummaries: number;
  readonly memories: number;
  readonly agentMessages: number;
  readonly systemNotes: number;
  // meiva:note
  // Server wall-clock span of this work block (epoch ms) under definition A:
  // `startedAtMs` is the first non-standing item's `started_at`; `endedAtMs`
  // is the last non-standing item's `ended_at`.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  readonly startedAtMs: number | null;
  readonly endedAtMs: number | null;
  readonly sdkCalls: readonly SdkCall[];
}

function isStandingContextItem(it: BackendTimelineItem): boolean {
  return it.kind === "system_note" && (!it.show_timestamp || it.source === HARNESS_SWITCH_SOURCE);
}

function isBlockTimedItem(it: BackendTimelineItem): boolean {
  return !isStandingContextItem(it) && !isEphemeralMarkerId(it.item_id);
}

interface BlockTiming {
  readonly startedAtMs: number | null;
  readonly endedAtMs: number | null;
}

function itemTiming(items: readonly BackendTimelineItem[]): BlockTiming {
  let startedAtMs: number | null = null;
  let endedAtMs: number | null = null;
  for (const it of items) {
    if (!isBlockTimedItem(it)) continue;
    const start = parseServerTimestampMs(it.started_at);
    startedAtMs ??= start;
    const latest = parseServerTimestampMs(it.ended_at) ?? start;
    if (latest !== null && (endedAtMs === null || latest > endedAtMs)) endedAtMs = latest;
  }
  if (startedAtMs !== null && endedAtMs !== null && endedAtMs < startedAtMs) endedAtMs = null;
  return { startedAtMs, endedAtMs };
}

export function summarizeTurn(items: readonly BackendTimelineItem[]): TurnSummary {
  let thinking = 0;
  let code = 0;
  let output = 0;
  const systemPrompts = 0;
  let compactSummaries = 0;
  let memories = 0;
  let agentMessages = 0;
  let systemNotes = 0;
  const sdkCounts = new Map<string, number>();

  for (const it of items) {
    if (it.kind === "reasoning") {
      thinking += 1;
    } else if (it.kind === "tool_call") {
      code += 1;
      if (it.sdk_calls) {
        for (const c of it.sdk_calls) {
          sdkCounts.set(c.method, (sdkCounts.get(c.method) ?? 0) + c.count);
        }
      }
    } else if (it.kind === "tool_call_output") {
      output += 1;
    } else if (it.kind === "system_note") {
      if (it.note_type === "compact_summary" || it.note_type === "compact_request") {
        compactSummaries += 1;
      } else if (it.note_type === "peer_message") {
        agentMessages += 1;
      } else if (classifyMarker(it.source, it.payload).kind === "memory") {
        memories += 1;
      } else {
        systemNotes += 1;
      }
    } else {
      systemNotes += 1;
    }
  }
  const sdkCalls = orderSdkCalls(
    [...sdkCounts.entries()].map(([method, count]) => ({ method, count })),
  );
  const { startedAtMs, endedAtMs } = itemTiming(items);

  return {
    thinking,
    code,
    output,
    turns: Math.max(thinking, code, output),
    systemPrompts,
    compactSummaries,
    memories,
    agentMessages,
    systemNotes,
    startedAtMs,
    endedAtMs,
    sdkCalls,
  };
}

export function turnSummaryEqual(a: TurnSummary, b: TurnSummary): boolean {
  if (a === b) return true;
  for (const key of Object.keys(a) as (keyof TurnSummary)[]) {
    if (key !== "sdkCalls" && a[key] !== b[key]) return false;
  }
  return (
    a.sdkCalls.length === b.sdkCalls.length &&
    a.sdkCalls.every((call, index) =>
      call.method === b.sdkCalls[index].method && call.count === b.sdkCalls[index].count)
  );
}

export function formatTurnSummary(summary: TurnSummary): string {
  const parts: string[] = [];
  if (summary.turns > 0) {
    parts.push(`${summary.turns} ${summary.turns === 1 ? "turn" : "turns"}`);
  }
  // meiva:note
  // Omit the ever-present system prompt from the collapsed turn label while
  // keeping compact summaries, memories, system notes, and agent messages in sentence case.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
  if (summary.compactSummaries > 0) {
    parts.push(
      summary.compactSummaries === 1
        ? "compact summary"
        : `${summary.compactSummaries} compact summaries`,
    );
  }
  if (summary.memories > 0) {
    parts.push(`${summary.memories} ${summary.memories === 1 ? "memory" : "memories"}`);
  }
  if (summary.systemNotes > 0) {
    parts.push(`${summary.systemNotes} ${summary.systemNotes === 1 ? "system note" : "system notes"}`);
  }
  if (summary.agentMessages > 0) {
    parts.push(
      `${summary.agentMessages} ${summary.agentMessages === 1 ? "agent message" : "agent messages"}`,
    );
  }
  return parts.join(" · ");
}
