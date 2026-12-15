// meiva:note
// Pure turn-collapse classification, summary aggregation, and grouping for the
// conversation timeline. classifyItem splits primary user-readable messages from
// secondary work/context items (including pre-token llmWaiting thinking items
// and system markers); groupIntoTurns folds maximal runs of adjacent
// secondary items into collapsible TurnBlocks.
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md

import type { BackendTimelineItem } from "@/lib/contracts/types";
import { isEphemeralMarkerId } from "@/lib/fold";
import { AGENT_PREFIX, EXTERNAL_AGENT_PREFIX } from "@/lib/format/inbound-source";
import { orderSdkCalls, type SdkCall } from "@/lib/format/item-summary";
import { repairStreamingMarkdown } from "@/lib/markdown/streaming-repair";
import enMessages from "../../../../messages/en";

import { classifyMarker, HARNESS_SWITCH_SOURCE, isSilentMarker } from "./marker-classify";
import { parseServerTimestampMs } from "./reasoning-clock";

export type TurnTranslator = (
  key: string,
  values?: Record<string, string | number>,
) => string;

const EN_TURN: TurnTranslator = (key, values) => {
  const dict: Record<string, string> = (
    enMessages as unknown as Record<string, Record<string, string>>
  ).timeline;
  let s = dict[key] ?? key;
  if (values) {
    for (const [k, v] of Object.entries(values)) {
      s = s.replaceAll(`{${k}}`, String(v));
    }
  }
  return s;
};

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
  inbound_chat: true,
  inbound_compact_summary: true,
  inbound_compact_request: true,
  attach: true,
  agent_chat: true,
  agent_code: true,
  agent_reasoning: true,
  code_output: true,
  system_prompt: true,
  system_marker: true,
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
// note the agent read now renders (user ruling 2026-11-09).
// meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
const MARKDOWN_SYNTAX_OR_SPACE = /^[\s#*_~`>|+=-]*$/u;
const FENCE_OPEN_ONLY = /^\s*(?:`{3,}|~{3,})[^\n]*\n?\s*$/u;

export type MarkdownMetadataClassifier = (content: string) => boolean;

export function hasDrawableReplyText(
  item: BackendTimelineItem, isMetadataOnly?: MarkdownMetadataClassifier,
): boolean {
  if (isMetadataOnly?.(item.payload)) return false;
  const streaming = Boolean(item.partial) || item.rawChatPayload !== undefined;
  if (!streaming) return item.payload.trim().length > 0;
  if (MARKDOWN_SYNTAX_OR_SPACE.test(item.payload) || FENCE_OPEN_ONLY.test(item.payload)) return false;
  const repaired = repairStreamingMarkdown(item.payload);
  return !MARKDOWN_SYNTAX_OR_SPACE.test(repaired) && !FENCE_OPEN_ONLY.test(repaired);
}

export function isSilentTimelineItem(
  item: BackendTimelineItem, isMetadataOnly?: MarkdownMetadataClassifier,
): boolean {
  if (item.runtimeTurnBoundary || !isRenderedKind(item.kind)) return true;
  if (item.kind === "system_marker" && isSilentMarker(item.source, item.payload)) {
    return true;
  }
  if (
    item.kind === "agent_chat" && !item.files?.length && !item.images?.length &&
    !hasDrawableReplyText(item, isMetadataOnly)
  ) return true;
  if (
    item.kind === "inbound_chat" &&
    item.source === "user" &&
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
    case "agent_chat":
      return item.user_facing === false ? "secondary" : "primary";
    case "inbound_chat":
      return inboundKind(item.source) === "human" ? "primary" : "secondary";
    case "attach":
    case "agent_reasoning":
    case "agent_code":
    case "code_output":
    case "inbound_compact_summary":
    case "inbound_compact_request":
    case "system_prompt":
    case "system_marker":
      return "secondary";
  }
  const _exhaustive: never = item.kind;
  console.warn("[timeline] classifyItem: unknown item kind", _exhaustive);
  return "bare";
}

export interface TurnSummary {
  readonly total: number;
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
  // is the last non-standing item's `ended_at`. Host blocks span their earliest
  // known turn start and latest known end, with the end open while any turn is active.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
  readonly startedAtMs: number | null;
  readonly endedAtMs: number | null;
  readonly sdkCalls: readonly SdkCall[];
}

function isStandingContextItem(it: BackendTimelineItem): boolean {
  return (
    it.kind === "system_prompt" ||
    (it.kind === "system_marker" && (!it.show_timestamp || it.source === HARNESS_SWITCH_SOURCE))
  );
}

function isBlockTimedItem(it: BackendTimelineItem): boolean {
  return Boolean(it.runtimeTurnBoundary) ||
    (!it.llmWaiting && !isStandingContextItem(it) && !isEphemeralMarkerId(it.item_id));
}

interface BlockTiming {
  readonly startedAtMs: number | null;
  readonly endedAtMs: number | null;
}

function itemTiming(items: readonly BackendTimelineItem[], hostTurn?: NonNullable<BackendTimelineItem["hostWorkTurn"]>): BlockTiming {
  let startedAtMs = parseServerTimestampMs(hostTurn?.startedAt);
  let endedAtMs = parseServerTimestampMs(hostTurn?.endedAt);
  const deriveEnd = endedAtMs === null;
  for (const it of items) {
    if (!isBlockTimedItem(it)) continue;
    const start = parseServerTimestampMs(it.started_at ?? (hostTurn ? it.created_at : null));
    startedAtMs ??= it.runtimeDisplayOpenedAt ?? start;
    if (!deriveEnd) continue;
    const latest = parseServerTimestampMs(it.ended_at ?? (hostTurn ? it.created_at ?? it.started_at : it.started_at));
    if (latest !== null && (endedAtMs === null || latest > endedAtMs)) endedAtMs = latest;
  }
  if (startedAtMs !== null && endedAtMs !== null && endedAtMs < startedAtMs) endedAtMs = null;
  return { startedAtMs, endedAtMs };
}

function summarizeBlockTiming(items: readonly BackendTimelineItem[], prompt?: BackendTimelineItem): BlockTiming {
  const turns = new Map<string, {
    hostTurn: NonNullable<BackendTimelineItem["hostWorkTurn"]>;
    steps: BackendTimelineItem[];
  }>();
  for (const item of prompt ? [prompt, ...items] : items) {
    const hostTurn = item.hostWorkTurn;
    if (!hostTurn) continue;
    const turn = turns.get(hostTurn.id) ?? { hostTurn, steps: [] };
    if (item.kind !== "inbound_chat") turn.steps.push(item);
    turns.set(hostTurn.id, turn);
  }
  if (!turns.size) return itemTiming(items);

  let startedAtMs: number | null = null;
  let endedAtMs: number | null = null;
  let active = false;
  for (const { hostTurn, steps } of turns.values()) {
    const timing = itemTiming(steps, hostTurn);
    if (timing.startedAtMs !== null) startedAtMs = Math.min(startedAtMs ?? Infinity, timing.startedAtMs);
    if (timing.endedAtMs !== null) endedAtMs = Math.max(endedAtMs ?? -Infinity, timing.endedAtMs);
    active ||= hostTurn.active;
  }
  return { startedAtMs, endedAtMs: active ? null : endedAtMs };
}

export function summarizeTurn(items: readonly BackendTimelineItem[], prompt?: BackendTimelineItem): TurnSummary {
  let total = 0;
  let thinking = 0;
  let code = 0;
  let output = 0;
  let systemPrompts = 0;
  let compactSummaries = 0;
  let memories = 0;
  let agentMessages = 0;
  let systemNotes = 0;
  const sdkCounts = new Map<string, number>();

  for (const it of items) {
    if (it.runtimeTurnBoundary) continue;
    total += 1;
    if (it.llmWaiting) continue;
    if (it.kind === "agent_reasoning") {
      thinking += 1;
    } else if (it.kind === "agent_code") {
      code += 1;
      if (it.sdk_calls) {
        for (const c of it.sdk_calls) {
          sdkCounts.set(c.method, (sdkCounts.get(c.method) ?? 0) + c.count);
        }
      }
    } else if (it.kind === "code_output") {
      output += 1;
    } else if (it.kind === "system_prompt") {
      systemPrompts += 1;
    } else if (it.kind === "inbound_compact_summary" || it.kind === "inbound_compact_request") {
      compactSummaries += 1;
    } else if (it.kind === "inbound_chat") {
      const sender = inboundKind(it.source);
      if (sender === "agent" || sender === "external_agent") agentMessages += 1;
      else systemNotes += 1;
    } else if (it.kind === "agent_chat" && it.hostWorkTurn) {
      agentMessages += 1;
    } else if (it.kind === "system_marker") {
      if (classifyMarker(it.source, it.payload).kind === "memory") memories += 1;
      else systemNotes += 1;
    } else {
      // meiva:note
      // `attach` and non-user-facing `agent_chat` (internal background-wake notes)
      // land here so every secondary member contributes to a non-empty summary count.
      // meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
      systemNotes += 1;
    }
  }
  const sdkCalls = orderSdkCalls(
    [...sdkCounts.entries()].map(([method, count]) => ({ method, count })),
  );
  const { startedAtMs, endedAtMs } = summarizeBlockTiming(items, prompt);

  return {
    total,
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

export function formatTurnSummary(summary: TurnSummary, t: TurnTranslator = EN_TURN): string {
  const parts: string[] = [];
  if (summary.turns > 0) {
    parts.push(
      t("turns", {
        count: summary.turns,
        unit: t(summary.turns === 1 ? "turnSingular" : "turnPlural"),
      }),
    );
  }
  // meiva:note
  // Omit the ever-present system prompt from the collapsed turn label while
  // keeping compact summaries, memories, system notes, and agent messages in sentence case.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/timeline-view.md
  if (summary.compactSummaries > 0) {
    parts.push(
      summary.compactSummaries === 1
        ? t("compactSummarySingular")
        : t("compactSummaries", {
            count: summary.compactSummaries,
            unit: t("compactSummariesPlural"),
          }),
    );
  }
  if (summary.memories > 0) {
    parts.push(
      t("memories", {
        count: summary.memories,
        unit: t(summary.memories === 1 ? "memory" : "memories_plural"),
      }),
    );
  }
  if (summary.systemNotes > 0) {
    parts.push(
      t("systemNotes", {
        count: summary.systemNotes,
        unit: t(summary.systemNotes === 1 ? "systemNoteSingular" : "systemNotesPlural"),
      }),
    );
  }
  if (summary.agentMessages > 0) {
    parts.push(
      t("agentMessages", {
        count: summary.agentMessages,
        unit: t(summary.agentMessages === 1 ? "agentMessageSingular" : "agentMessagesPlural"),
      }),
    );
  }
  return parts.join(" · ");
}

export type TimelineGroup =
  | { readonly kind: "single"; readonly item: BackendTimelineItem; readonly index: number }
  | {
      readonly kind: "turn";
      readonly items: readonly BackendTimelineItem[];
      readonly startIndex: number;
      readonly summary: TurnSummary;
    };

export function groupIntoTurns(
  items: readonly BackendTimelineItem[],
  opts: { readonly collapseTurns: boolean; readonly liveIndex: number | null },
): TimelineGroup[] {
  if (!opts.collapseTurns) {
    return items.map((item, index) => ({ kind: "single", item, index }));
  }

  const groups: TimelineGroup[] = [];
  let run: BackendTimelineItem[] = [];
  let runStart = 0;

  const flush = () => {
    if (run.length === 0) return;
    groups.push({ kind: "turn", items: run, startIndex: runStart, summary: summarizeTurn(run) });
    run = [];
  };

  items.forEach((item, index) => {
    if (isSilentTimelineItem(item)) return;
    const cls = classifyItem(item);
    const groupable = cls === "secondary";

    if (groupable) {
      if (run.length === 0) runStart = index;
      run.push(item);
    } else {
      flush();
      groups.push({ kind: "single", item, index });
    }
  });
  flush();
  return groups;
}
