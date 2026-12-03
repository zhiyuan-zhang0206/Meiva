import { DISPLAY_TO_USER, HIDE_FROM_USER, USER_REPLY_HEADER } from "../contracts/constants-generated";

// meiva:link base/agents/messages/reply_intent.py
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

// meiva:link base/agents/messages/reply_intent.py
function stripUserReplyPrefix(text: string): {
  readonly matched: boolean;
  readonly body: string;
} {
  const trimmed = text.trimStart();
  if (!trimmed.startsWith(USER_REPLY_HEADER)) {
    return { matched: false, body: text };
  }
  return { matched: true, body: stripHeaderSeparator(trimmed.slice(USER_REPLY_HEADER.length)) };
}

export function resolveStreamingChat(
  rawText: string,
  nonHumanWake: boolean,
  explicitVisibility: boolean,
  mode?: "naive" | "prefix" | "sdk",
): { readonly payload: string; readonly user_facing: boolean } {
  if (mode === "sdk") return { payload: rawText, user_facing: false };
  if (mode === "naive") return { payload: rawText, user_facing: Boolean(rawText.trim()) };
  if (mode === "prefix" || explicitVisibility) {
    const trimmed = rawText.trimStart();
    for (const [marker, visible] of [
      [DISPLAY_TO_USER, true],
      [HIDE_FROM_USER, false],
    ] as const) {
      if (trimmed.startsWith(marker)) {
        const body = stripHeaderSeparator(trimmed.slice(marker.length));
        return body.trim()
          ? { payload: body, user_facing: visible }
          : { payload: "", user_facing: false };
      }
    }
    if (DISPLAY_TO_USER.startsWith(trimmed) || HIDE_FROM_USER.startsWith(trimmed)) {
      return { payload: "", user_facing: false };
    }
    return { payload: rawText, user_facing: false };
  }
  const { matched, body } = stripUserReplyPrefix(rawText);
  if (nonHumanWake) {
    if (matched && body.trim().length > 0) {
      return { payload: body, user_facing: true };
    }
    return { payload: rawText, user_facing: false };
  }
  return { payload: matched ? body : rawText, user_facing: true };
}
