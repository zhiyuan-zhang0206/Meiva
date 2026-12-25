import { codeFence, parentElement, quoteExcluded } from "./selection-markdown";

export interface CodeSelectionResult {
  readonly text: string;
  readonly lineRange: string;
}

function clippedLineText(range: Range, codeNode: Element): string | null {
  const doc = codeNode.ownerDocument;
  const full = doc.createRange();
  full.selectNodeContents(codeNode);
  // Skip lines entirely before or after the selection (including triple-click end at offset 0).
  if (range.compareBoundaryPoints(Range.END_TO_START, full) >= 0) return null;
  if (range.compareBoundaryPoints(Range.START_TO_END, full) <= 0) return null;
  const clipped = full.cloneRange();
  if (range.compareBoundaryPoints(Range.START_TO_START, full) > 0) {
    clipped.setStart(range.startContainer, range.startOffset);
  }
  if (range.compareBoundaryPoints(Range.END_TO_END, full) < 0) {
    clipped.setEnd(range.endContainer, range.endOffset);
  }
  return clipped.toString();
}

/** Format a DOM selection within `[data-quote-code-body]` as a line-ranged code snippet. */
export function codeQuoteFromRange(
  range: Range,
  scope: Element,
  language: string,
): CodeSelectionResult | null {
  if (range.collapsed) return null;
  const start = parentElement(range.startContainer);
  const end = parentElement(range.endContainer);
  if (!start || !end) return null;
  const codeRoot = start.closest("[data-quote-code-body]");
  if (!codeRoot || !scope.contains(codeRoot) || codeRoot !== end.closest("[data-quote-code-body]")) {
    return null;
  }
  if (start.closest(quoteExcluded) || end.closest(quoteExcluded)) return null;

  const lineEls = Array.from(codeRoot.querySelectorAll("[data-line-number]"));
  if (lineEls.length === 0) return null;

  const hits: { number: number; text: string }[] = [];
  for (const lineEl of lineEls) {
    const rawNum = Number(lineEl.getAttribute("data-line-number"));
    if (!Number.isInteger(rawNum) || rawNum < 1) continue;
    const codeNode = lineEl.querySelector("[data-code-line]") ?? lineEl;
    const text = clippedLineText(range, codeNode);
    if (text === null) continue;
    hits.push({ number: rawNum, text });
  }
  if (hits.length === 0) return null;

  // Trim trailing zero-width line hits caused by triple-click selections landing on offset 0.
  while (hits.length > 1 && hits[hits.length - 1].text === "") hits.pop();
  while (hits.length > 1 && hits[0].text === "") hits.shift();

  const first = hits[0].number;
  const last = hits[hits.length - 1].number;
  const rawText = hits.map((hit) => hit.text).join("\n").replace(/\n+$/, "");
  if (!rawText.trim()) return null;

  const lineRange = first === last ? `L${first}` : `L${first}-L${last}`;
  if (language === "text") {
    return { text: rawText, lineRange };
  }
  const fence = codeFence(rawText, 3);
  return { text: `${fence}${language}\n${rawText}\n${fence}`, lineRange };
}
