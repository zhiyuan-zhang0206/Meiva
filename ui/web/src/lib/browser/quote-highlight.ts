const QUOTE_HIGHLIGHT = "quote-jump";
const styledDocuments = new WeakSet<Document>();

export function paintQuoteRanges(target: HTMLElement, ranges: readonly Range[]): () => void {
  const document = target.ownerDocument;
  const page: {
    CSS?: { highlights?: HighlightRegistry };
    Highlight?: typeof Highlight;
    CSSStyleSheet: typeof CSSStyleSheet;
  } | null = document.defaultView;
  const highlights = page?.CSS?.highlights;
  if (highlights && page.Highlight) {
    // Adopt the browser's selector directly, as the CSS optimizer does not parse ::highlight().
    if (!styledDocuments.has(document)) {
      const sheet = new page.CSSStyleSheet();
      sheet.replaceSync(`::highlight(${QUOTE_HIGHLIGHT}) { background-color: var(--quote-highlight); }`);
      document.adoptedStyleSheets = [...document.adoptedStyleSheets, sheet];
      styledDocuments.add(document);
    }
    const highlight = new page.Highlight();
    for (const range of ranges) highlight.add(range);
    highlights.set(QUOTE_HIGHLIGHT, highlight);
    return () => {
      if (highlights.get(QUOTE_HIGHLIGHT) === highlight) highlights.delete(QUOTE_HIGHLIGHT);
    };
  }

  // The box moves with the row on scroll. Only the matched text's line rectangles are painted.
  const overlay = document.createElement("div");
  overlay.className = "quote-jump-overlay";
  overlay.setAttribute("aria-hidden", "true");
  const origin = target.getBoundingClientRect();
  for (const range of ranges) {
    for (const rect of range.getClientRects()) {
      if (rect.width === 0 || rect.height === 0) continue;
      const mark = document.createElement("span");
      mark.style.left = `${rect.left - origin.left}px`;
      mark.style.top = `${rect.top - origin.top}px`;
      mark.style.width = `${rect.width}px`;
      mark.style.height = `${rect.height}px`;
      overlay.append(mark);
    }
  }
  target.classList.add("quote-jump-overlay-host");
  target.append(overlay);
  return () => {
    overlay.remove();
    target.classList.remove("quote-jump-overlay-host");
  };
}
