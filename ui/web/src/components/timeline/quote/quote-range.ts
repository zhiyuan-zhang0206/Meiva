import { quoteExcluded } from "@/components/quote/selection-markdown";

const QUOTE_BODY = "[data-quote-body]";
const BLOCK = "address,article,aside,blockquote,br,dd,div,dl,dt,figcaption,figure,h1,h2,h3,h4,h5,h6,hr,li,ol,p,pre,section,table,td,th,tr,ul";

interface TextRun {
  node: Text;
  offset: number;
  start: number;
  end: number;
}

// The capture stores Markdown. Comparing the excerpt and source after rendering removes
// Markdown syntax while keeping DOM offsets and word boundaries across blocks.
function projectText(root: Element): { text: string; runs: TextRun[] } {
  let text = "";
  const runs: TextRun[] = [];
  const separate = () => {
    if (text && !text.endsWith(" ")) text += " ";
  };
  const visit = (node: Node) => {
    if (node instanceof Text) {
      for (const match of node.data.matchAll(/\s+|\S+/g)) {
        const value = match[0];
        const start = text.length;
        if (/^\s/.test(value)) separate();
        else text += value;
        if (text.length > start) runs.push({ node, offset: match.index, start, end: text.length });
      }
    } else if (node instanceof Element && !node.matches(quoteExcluded + ",svg,.katex-mathml")) {
      const block = node.matches(BLOCK);
      if (block) separate();
      if (!node.matches(QUOTE_BODY)) node.childNodes.forEach(visit);
      if (block) separate();
    }
  };
  root.childNodes.forEach(visit);
  return { text: text.trimEnd(), runs };
}

export function quoteExcerptText(excerpt: Element): string {
  return projectText(excerpt).text;
}

// One range per text node keeps any intervening controls or nested quotes out of the paint.
export function findQuoteRanges(row: Element, excerpt: string): Range[] {
  if (!excerpt) return [];
  for (const body of row.querySelectorAll(QUOTE_BODY)) {
    if (body.closest(quoteExcluded)) continue;
    const { text, runs } = projectText(body);
    const start = text.indexOf(excerpt);
    if (start < 0) continue;
    const end = start + excerpt.length;
    const ranges: Range[] = [];
    for (const run of runs) {
      if (run.end <= start) continue;
      if (run.start >= end) break;
      const from = run.offset + Math.max(0, start - run.start);
      const to = run.offset + Math.min(run.end, end) - run.start;
      const last = ranges.at(-1);
      if (last?.endContainer === run.node) {
        last.setEnd(run.node, to);
      } else {
        const range = body.ownerDocument.createRange();
        range.setStart(run.node, from);
        range.setEnd(run.node, to);
        ranges.push(range);
      }
    }
    return ranges;
  }
  return [];
}

export function quoteStartInViewport(top: number, bottom: number, excerptHeight: number): number {
  return top + Math.max(0, (bottom - top - excerptHeight) / 2);
}
