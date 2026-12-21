export const MAX_LABEL_LENGTH = 256;

function hasControlChar(text: string): boolean {
  for (const ch of text) {
    const code = ch.codePointAt(0);
    if (code !== undefined && (code < 0x20 || (code >= 0x7f && code <= 0x9f))) return true;
  }
  return false;
}

export function validateLabelDraft(raw: string):
  | { readonly ok: true; readonly value: string }
  | { readonly ok: false; readonly error: string } {
  const value = raw.trim();
  if (hasControlChar(value)) {
    return { ok: false, error: "Agent label cannot contain control characters or line breaks." };
  }
  if (Array.from(value).length > MAX_LABEL_LENGTH) {
    return { ok: false, error: `Agent label must be at most ${MAX_LABEL_LENGTH} characters.` };
  }
  return { ok: true, value };
}
