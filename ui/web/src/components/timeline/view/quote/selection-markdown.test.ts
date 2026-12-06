import { describe, expect, it } from "vitest";
import { selectionMarkdown } from "./selection-markdown";

function select(html: string, start: string, from: number, end = start, to?: number): string {
  const body = document.createElement("div");
  body.innerHTML = html;
  const range = document.createRange();
  const first = body.querySelector(start)!.firstChild!;
  const last = body.querySelector(end)!.firstChild!;
  range.setStart(first, from);
  range.setEnd(last, to ?? last.textContent!.length);
  return selectionMarkdown(range, body);
}

describe("Markdown from a rendered selection", () => {
  it("closes partial formatting, inline code and links", () => {
    const html = '<p>before <strong>bold</strong> and <code>one`two</code> or <a href="https://example.com/a(b)">linked</a> after</p>';
    expect(select(html, "strong", 1, "a", 4)).toBe(
      "**old** and ``one`two`` or [link](<https://example.com/a(b)>)",
    );
    expect(select(html, "code", 3, "code", 5)).toBe("`` `t ``");
  });

  it("preserves code fence language, indentation and multiple blank lines", () => {
    const html = '<pre><code class="language-ts"><span>before</span><span>  a\n\n\n  ```\n  b</span><span>after</span></code></pre>';
    expect(select(html, "code > span:nth-child(2)", 0)).toBe("````ts\n  a\n\n\n  ```\n  b\n````");
    const python = '<pre data-code-language="python"><div><span>before</span></div><div><span>  first</span></div><div><span>  second</span></div></pre>';
    expect(select(python, "div:nth-child(2) span", 0, "div:nth-child(3) span", 5)).toBe(
      "```python\n  first\n  sec\n```",
    );
  });

  it("keeps selected table columns aligned without copying an unselected header", () => {
    const html = "<table><thead><tr><th>A</th><th>B</th><th>C</th></tr></thead>"
      + "<tbody><tr><td>left</td><td>middle</td><td>right</td></tr>"
      + "<tr><td>one</td><td>two</td><td>three</td></tr></tbody></table>";
    expect(select(html, "tr:nth-child(1) td:nth-child(2)", 3, "tr:nth-child(2) td:nth-child(1)", 2)).toBe(
      "|  |  |  |\n| --- | --- | --- |\n|  | dle | right |\n| on |  |  |",
    );
    expect(select(html, "tr:nth-child(1) td:nth-child(2)", 1)).toBe("|  |\n| --- |\n| iddle |");
    expect(select(html, "th:nth-child(2)", 0, "td:nth-child(2)", 3)).toBe(
      "|  | B | C |\n| --- | --- | --- |\n| left | mid |  |",
    );
  });

  it("preserves numbering when a selection begins inside an ordered list", () => {
    const html = '<ol start="7"><li>first</li><li>second <em>item</em></li><li>third</li></ol>';
    expect(select(html, "li:nth-child(2)", 2, "li:nth-child(3)", 2)).toBe("8. cond *item*\n9. th");
  });

  it("uses LaTeX for a partly selected KaTeX formula", () => {
    const html = '<p><span class="katex"><span class="katex-mathml"><math><semantics><annotation encoding="application/x-tex">x^2 + y</annotation></semantics></math></span><span class="katex-html"><span class="glyph">x</span><span>2+y</span></span></span></p>';
    expect(select(html, ".glyph", 0)).toBe("\\(x^2 + y\\)");
  });

  it("escapes literal Markdown and leaves intervening controls and quotes out", () => {
    const html = '<p id="lead">[x] &amp; # literal</p><div data-quote-exclude>hidden quote</div>'
      + '<button>Copy</button><p id="last">## still literal</p>';
    expect(select(html, "#lead", 0, "#last")).toBe("\\[x\\] &amp; # literal\n\n#\\# still literal");
  });
});
