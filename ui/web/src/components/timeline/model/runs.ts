// meiva:note
// Pure turn-collapse classification, summary aggregation, and grouping for the
// conversation timeline. classifyItem splits primary user-readable messages from
// secondary work/context items (including pre-token llmWaiting thinking items
// and system markers); segments.ts folds maximal runs of adjacent
// secondary items into collapsible TurnBlocks.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { AGENT_PREFIX, EXTERNAL_AGENT_PREFIX } from "@/lib/format/inbound-source";
import { orderSdkCalls, type SdkCall } from "@/lib/format/item-summary";
import { repairStreamingMarkdown } from "@/lib/markdown/streaming-repair";

import { FAILURE_SOURCE, isSilentMarker } from "./marker-classify";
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

// meiva:note
// What the user said to the Agent: a message, or their answers to its questions. The Agent reads an
// answer as a system note; the conversation shows both as the user's own words.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/question-answers.md
export function isFromUser(item: BackendTimelineItem): boolean {
  return item.kind === "user_message" || isQuestionAnswer(item);
}

export function isQuestionAnswer(item: BackendTimelineItem): boolean {
  return item.kind === "system_note" && item.note_type === "question_answer";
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
      return item.source === FAILURE_SOURCE || isQuestionAnswer(item) ? "primary" : "secondary";
  }
  const _exhaustive: never = item.kind;
  console.warn("[timeline] classifyItem: unknown item kind", _exhaustive);
  return "bare";
}

export interface TurnSummary {
  readonly hasWork: boolean;
  readonly sdkCalls: readonly SdkCall[];
}

export function summarizeTurn(items: readonly BackendTimelineItem[]): TurnSummary {
  let hasWork = false;
  const sdkCounts = new Map<string, number>();

  for (const item of items) {
    if (item.kind === "reasoning" || item.kind === "tool_call" || item.kind === "tool_call_output") {
      hasWork = true;
    }
    if (item.kind !== "tool_call") continue;
    for (const call of item.sdk_calls ?? []) {
      sdkCounts.set(call.method, (sdkCounts.get(call.method) ?? 0) + call.count);
    }
  }

  const sdkCalls = orderSdkCalls(
    [...sdkCounts.entries()].map(([method, count]) => ({ method, count })),
  );
  return { hasWork, sdkCalls };
}

export function turnSummaryEqual(a: TurnSummary, b: TurnSummary): boolean {
  if (a === b) return true;
  return (
    a.hasWork === b.hasWork &&
    a.sdkCalls.length === b.sdkCalls.length &&
    a.sdkCalls.every((call, index) =>
      call.method === b.sdkCalls[index].method && call.count === b.sdkCalls[index].count)
  );
}
