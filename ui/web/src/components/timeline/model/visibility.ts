// Pure stateless read-time visibility classification mirroring
// `base/agents/messages/reply_intent.py` and `meiva_meta_harness/domain/timeline/visibility.py`.
// Stored `timeline_items.payload` holds the raw text emitted by the model or harness;
// display stripping and primary vs. secondary routing happen exclusively here at read time.

import {
  DISPLAY_TO_USER,
  HIDE_FROM_USER,
  USER_REPLY_HEADER,
} from "@/lib/contracts/constants-generated";
import type { BackendTimelineItem } from "@/lib/contracts/types";

export interface AssistantVisibility {
  readonly displayText: string;
  readonly userFacing: boolean;
}

export interface AssistantVisibilityInput {
  readonly kind: BackendTimelineItem["kind"];
  readonly payload: string;
  readonly source?: string | null;
  readonly reply_mode?: "naive" | "prefix" | "bridge" | null;
  readonly non_human_wake?: boolean | null;
  readonly explicit_visibility?: boolean | null;
}

function stripHeaderSeparator(rest: string): string {
  let idx = 0;
  while (idx < rest.length && (rest[idx] === " " || rest[idx] === "\t")) {
    idx += 1;
  }
  if (idx < rest.length && rest[idx] === "\r") {
    idx += 1;
    if (idx < rest.length && rest[idx] === "\n") {
      idx += 1;
    }
  } else if (idx < rest.length && rest[idx] === "\n") {
    idx += 1;
  }
  return rest.slice(idx);
}

export function parseReplyVisibility(
  text: string,
): { readonly displayText: string; readonly visible: boolean } | null {
  const trimmed = text.trimStart();
  for (const [marker, visible] of [
    [DISPLAY_TO_USER, true],
    [HIDE_FROM_USER, false],
  ] as const) {
    if (trimmed.startsWith(marker)) {
      const body = stripHeaderSeparator(trimmed.slice(marker.length));
      return body.trim().length > 0
        ? { displayText: body, visible }
        : { displayText: "", visible: false };
    }
  }
  return null;
}

function resolvePrefixReply(
  text: string,
): { readonly displayText: string; readonly visible: boolean } | null {
  const parsed = parseReplyVisibility(text);
  if (parsed !== null) return parsed;
  const trimmed = text.trimStart();
  if (DISPLAY_TO_USER.startsWith(trimmed) || HIDE_FROM_USER.startsWith(trimmed)) {
    return { displayText: "", visible: false };
  }
  return null;
}

export function stripUserReplyPrefix(
  text: string,
): { readonly matched: boolean; readonly body: string } {
  const trimmed = text.trimStart();
  if (!trimmed.startsWith(USER_REPLY_HEADER)) {
    return { matched: false, body: text };
  }
  return { matched: true, body: stripHeaderSeparator(trimmed.slice(USER_REPLY_HEADER.length)) };
}

export function classifyAssistantReply(item: AssistantVisibilityInput): AssistantVisibility {
  if (item.kind !== "assistant_message") {
    return {
      displayText: item.payload,
      userFacing: item.kind === "user_message",
    };
  }
  const replyMode = item.reply_mode ?? null;
  const nonHumanWake = Boolean(item.non_human_wake);
  const explicitVisibility = Boolean(item.explicit_visibility);
  const source = item.source ?? null;

  if (replyMode === "bridge") {
    return { displayText: item.payload, userFacing: true };
  }
  if (source === "native" && replyMode === null && !explicitVisibility) {
    return { displayText: item.payload, userFacing: false };
  }
  if (replyMode === "naive") {
    return { displayText: item.payload, userFacing: item.payload.trim().length > 0 };
  }
  if (replyMode === "prefix" || explicitVisibility) {
    const resolved = resolvePrefixReply(item.payload);
    if (resolved !== null) {
      return { displayText: resolved.displayText, userFacing: resolved.visible };
    }
    return { displayText: item.payload, userFacing: false };
  }
  const legacy = stripUserReplyPrefix(item.payload);
  if (legacy.matched) {
    return legacy.body.trim().length > 0
      ? { displayText: legacy.body, userFacing: true }
      : { displayText: "", userFacing: false };
  }
  return { displayText: item.payload, userFacing: !nonHumanWake };
}

export function isUserFacingAssistantMessage(item: AssistantVisibilityInput): boolean {
  return item.kind === "assistant_message" && classifyAssistantReply(item).userFacing;
}

export function displayPayloadFor(item: AssistantVisibilityInput): string {
  return item.kind === "assistant_message" ? classifyAssistantReply(item).displayText : item.payload;
}
