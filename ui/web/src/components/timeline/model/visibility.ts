// Pure stateless read-time visibility classification mirroring
// `base/agents/messages/reply_intent.py` and `mmhr/domain/timeline/visibility.py`.
// Stored `timeline_items.payload` holds the raw text emitted by the model or harness;
// display stripping and primary vs. secondary routing happen exclusively here at read time.

import { DISPLAY_TO_USER, HIDE_FROM_USER } from "@/lib/contracts/constants-generated";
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

function trimReplyStart(text: string): string {
  // Match Python str.lstrip() so the host and browser agree on the same payload.
  // eslint-disable-next-line no-control-regex -- Python also treats U+001C through U+001F as whitespace.
  return text.replace(/^[\p{White_Space}\u001C-\u001F]+/u, "");
}

function stripMarkerSeparator(rest: string): string {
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
  const trimmed = trimReplyStart(text);
  for (const [marker, visible] of [
    [DISPLAY_TO_USER, true],
    [HIDE_FROM_USER, false],
  ] as const) {
    if (trimmed.startsWith(marker)) {
      const body = stripMarkerSeparator(trimmed.slice(marker.length));
      return trimReplyStart(body).length > 0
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
  const trimmed = trimReplyStart(text);
  if (DISPLAY_TO_USER.startsWith(trimmed) || HIDE_FROM_USER.startsWith(trimmed)) {
    return { displayText: "", visible: false };
  }
  return null;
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
    const parsed = parseReplyVisibility(item.payload);
    return parsed === null
      ? { displayText: item.payload, userFacing: true }
      : { displayText: parsed.displayText, userFacing: parsed.visible };
  }
  if (source === "native" && replyMode === null && !explicitVisibility) {
    return { displayText: item.payload, userFacing: false };
  }
  if (replyMode === "naive") {
    return { displayText: item.payload, userFacing: trimReplyStart(item.payload).length > 0 };
  }
  if (replyMode === "prefix" || explicitVisibility) {
    const resolved = resolvePrefixReply(item.payload);
    if (resolved !== null) {
      return { displayText: resolved.displayText, userFacing: resolved.visible };
    }
    return { displayText: item.payload, userFacing: false };
  }
  return { displayText: item.payload, userFacing: !nonHumanWake };
}

export function isUserFacingAssistantMessage(item: AssistantVisibilityInput): boolean {
  return item.kind === "assistant_message" && classifyAssistantReply(item).userFacing;
}

export function displayPayloadFor(item: AssistantVisibilityInput): string {
  return item.kind === "assistant_message" ? classifyAssistantReply(item).displayText : item.payload;
}
