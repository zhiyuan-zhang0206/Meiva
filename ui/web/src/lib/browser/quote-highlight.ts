import type { BrowserSize } from "./browser";

interface LineBounds {
  left: number;
  right: number;
  top: number;
  bottom: number;
}

export function quoteLineBounds(rects: readonly LineBounds[]): LineBounds[] {
  const lines: LineBounds[] = [];
  const ordered = rects
    .filter((rect) => rect.right > rect.left && rect.bottom > rect.top)
    .sort((a, b) => a.top - b.top);
  for (const rect of ordered) {
    const line = lines.at(-1);
    if (line && rect.top < line.bottom) {
      // Fill the gap between text runs, including padding around inline code.
      line.left = Math.min(line.left, rect.left);
      line.right = Math.max(line.right, rect.right);
      line.bottom = Math.max(line.bottom, rect.bottom);
    } else {
      lines.push({ left: rect.left, right: rect.right, top: rect.top, bottom: rect.bottom });
    }
  }
  return lines;
}

export function paintQuoteRanges(
  target: HTMLElement,
  ranges: readonly Range[],
  size: BrowserSize,
  durationMs: number,
  reducedMotion: boolean,
): () => void {
  const document = target.ownerDocument;
  const overlay = document.createElement("div");
  overlay.className = "quote-jump-overlay";
  overlay.setAttribute("aria-hidden", "true");
  target.classList.add("quote-jump-overlay-host");
  target.append(overlay);

  // Row-relative positions move with the timeline. Reflow and nested scroll
  // areas can change the line boxes within the row while the highlight fades.
  const draw = () => {
    const origin = overlay.getBoundingClientRect();
    const lines = quoteLineBounds(ranges.flatMap((range) => Array.from(range.getClientRects())));
    overlay.replaceChildren(...lines.map((line) => {
      const mark = document.createElement("span");
      mark.style.left = `${line.left - origin.left}px`;
      mark.style.top = `${line.top - origin.top}px`;
      mark.style.width = `${line.right - line.left}px`;
      mark.style.height = `${line.bottom - line.top}px`;
      return mark;
    }));
  };
  draw();
  const stopSizeWatch = size.observe(target, draw);
  target.addEventListener("scroll", draw, true);

  const animation = overlay.animate([
    { opacity: 1 },
    { opacity: 1, offset: 0.5, easing: reducedMotion ? "steps(1, end)" : "ease-out" },
    { opacity: 0 },
  ], { duration: durationMs, fill: "forwards" });
  const clear = () => {
    if (overlay.parentElement !== target) return;
    overlay.remove();
    target.classList.remove("quote-jump-overlay-host");
    target.removeEventListener("scroll", draw, true);
    stopSizeWatch();
    animation.cancel();
  };
  animation.addEventListener("finish", clear, { once: true });
  return clear;
}
