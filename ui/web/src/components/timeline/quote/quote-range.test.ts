import { describe, expect, it } from "vitest";

import { findQuoteRanges, quoteExcerptText, quoteStartInViewport } from "./quote-range";

function markup(html: string): HTMLDivElement {
  const root = document.createElement("div");
  root.innerHTML = html;
  return root;
}

describe("finding a rendered quote", () => {
  it("maps a multi-paragraph excerpt with inline markup to exact text offsets", () => {
    const row = markup('<header>Copied</header><div data-quote-exclude>same <strong>key</strong></div>'
      + '<div data-quote-body><p>Before same <strong>key</strong> <code>value</code> and <a href="/">link</a>.</p>'
      + '<p>Next&nbsp;    paragraph. After.</p></div>');
    const excerpt = markup('<p>same <strong>key</strong> <code>value</code> and <a href="/">link</a>.</p>'
      + '<p>Next paragraph.</p>');
    const ranges = findQuoteRanges(row, quoteExcerptText(excerpt));
    expect(ranges.map(String)).toEqual(["same ", "key", " ", "value", " and ", "link", ".", "Next\u00a0    paragraph."]);
    expect(ranges[0]?.startContainer).toBe(row.querySelector("[data-quote-body] p")?.firstChild);
    expect(ranges[0]?.startOffset).toBe(7);
    expect(ranges.at(-1)?.endOffset).toBe("Next\u00a0    paragraph.".length);
  });

  it("preserves inline adjacency and uses the first eligible occurrence for a legacy quote", () => {
    const row = markup('<div data-quote-body><div data-quote-exclude><div data-quote-body>repeat</div></div>'
      + '<p>re<strong>pe</strong>at</p><p>repeat</p></div>');
    const ranges = findQuoteRanges(row, "repeat");
    expect(ranges.map(String)).toEqual(["re", "pe", "at"]);
    expect(ranges[0]?.startContainer.parentElement).toBe(row.querySelector("p"));
  });

  it("ignores inline chrome and treats line breaks as whitespace", () => {
    const row = markup('<div data-quote-body>first<br><button>Copy</button>second and third</div>');
    expect(findQuoteRanges(row, "first second").map(String)).toEqual(["first", "second"]);
    expect(findQuoteRanges(row, "Copy")).toEqual([]);
  });

  it("cannot match a header or text across two distinct quote bodies", () => {
    const row = markup('<header>Header</header><div data-quote-body>first<div data-quote-body>second</div></div>');
    expect(findQuoteRanges(row, "Header")).toEqual([]);
    expect(findQuoteRanges(row, "first second")).toEqual([]);
    expect(findQuoteRanges(row, "absent")).toEqual([]);
  });
});

describe("placing the quote inside the visible timeline", () => {
  it("centers the excerpt between the sticky header and composer, or shows the start of a taller excerpt", () => {
    expect(quoteStartInViewport(100, 800, 160)).toBe(370);
    expect(quoteStartInViewport(100, 800, 950)).toBe(100);
  });
});
