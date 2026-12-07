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
    expect(select(html, "tr:nth-child(1) td:nth-child(1)", 2, "tr:nth-child(1) td:nth-child(2)", 3)).toBe(
      "|  |  |\n| --- | --- |\n| ft | mid |",
    );
    expect(select(html, "th:nth-child(2)", 0, "td:nth-child(2)", 3)).toBe(
      "|  | B | C |\n| --- | --- | --- |\n| left | mid |  |",
    );
    expect(select(html, "tr:nth-child(1) td:nth-child(2)", 1)).toBe("iddle");
    expect(select(html, "tr:nth-child(1) td:nth-child(2)", 0)).toBe("middle");
    expect(select(html, "th:nth-child(2)", 0)).toBe("B");
    expect(select("<table><tbody><tr><td>before <strong>bold</strong> after</td></tr></tbody></table>", "strong", 1, "strong", 3)).toBe("**ol**");
  });

  it("drops list prefixes for inline fragments inside one list item while preserving full-item and multi-item selections", () => {
    const ordered = "<ol><li>first item summary</li><li>per-unit 1.0x and 2.5x lock single-seed <code>seed = 42</code> conclusions into three-seed statistical standard. continuing next step.</li></ol>";
    const body = document.createElement("div");
    body.innerHTML = ordered;
    const secondItem = body.querySelector("li:nth-child(2)")!;
    const afterCode = secondItem.childNodes[2];
    const phrase = "three-seed statistical standard";
    const phraseStart = afterCode.textContent!.indexOf(phrase);
    const phraseRange = document.createRange();
    phraseRange.setStart(afterCode, phraseStart);
    phraseRange.setEnd(afterCode, phraseStart + phrase.length);
    expect(selectionMarkdown(phraseRange, body)).toBe(phrase);

    expect(select(ordered, "li:nth-child(2) code", 0, "li:nth-child(2) code", 4)).toBe("`seed`");
    expect(select(ordered, "li:nth-child(2)", 0, "li:nth-child(2)", 8)).toBe("per-unit");
    const fullItemRange = document.createRange();
    fullItemRange.setStart(secondItem.firstChild!, 0);
    fullItemRange.setEnd(afterCode, afterCode.textContent!.length);
    expect(selectionMarkdown(fullItemRange, body)).toBe(
      "2. per-unit 1.0x and 2.5x lock single-seed `seed = 42` conclusions into three-seed statistical standard. continuing next step.",
    );

    const unordered = "<ul><li>alpha beta gamma</li><li>delta</li></ul>";
    expect(select(unordered, "li:nth-child(1)", 6, "li:nth-child(1)", 10)).toBe("beta");
    expect(select(unordered, "li:nth-child(1)", 0)).toBe("- alpha beta gamma");
    expect(select(unordered, "li:nth-child(1)", 6, "li:nth-child(2)", 3)).toBe("- beta gamma\n- del");

    const numbered = '<ol start="7"><li>first</li><li>second <em>item</em></li><li>third</li></ol>';
    expect(select(numbered, "li:nth-child(2)", 2, "li:nth-child(3)", 2)).toBe("8. cond *item*\n9. th");
    expect(select(numbered, "li:nth-child(2) em", 0, "li:nth-child(2) em", 4)).toBe("*item*");
  });

  it("handles nested lists without adding outer list markers to inner selections", () => {
    const html = "<ol><li>first</li><li><p>outer label</p><ul><li>nested one</li><li>nested two</li></ul></li></ol>";
    expect(select(html, "ul li:nth-child(1)", 7)).toBe("one");
    expect(select(html, "ul li:nth-child(1)", 0)).toBe("- nested one");
    expect(select(html, "ul li:nth-child(1)", 0, "ul li:nth-child(2)", 10)).toBe("- nested one\n- nested two");
    expect(select(html, "li:nth-child(2) > p", 0, "ul li:nth-child(2)", 10)).toBe(
      "2. outer label\n\n   - nested one\n   - nested two",
    );
  });

  it("only wraps headings and blockquotes when the entire block is selected", () => {
    const heading = "<h2>exact code <code>root</code> cause</h2>";
    expect(select(heading, "h2", 6, "h2", 10)).toBe("code");
    expect(select(heading, "h2", 0, "h2", 5)).toBe("exact");
    expect(select(heading, "code", 0)).toBe("`root`");
    const headingBody = document.createElement("div");
    headingBody.innerHTML = heading;
    const fullHeading = document.createRange();
    fullHeading.selectNodeContents(headingBody.querySelector("h2")!);
    expect(selectionMarkdown(fullHeading, headingBody)).toBe("## exact code `root` cause");

    const quote = "<blockquote><p>before target phrase after</p></blockquote>";
    expect(select(quote, "p", 7, "p", 20)).toBe("target phrase");
    expect(select(quote, "p", 0)).toBe("> before target phrase after");
  });

  it("ignores svg titles when checking full-item coverage and preserves task list checkboxes", () => {
    const withSvg = "<ul><li><svg><title>bullet</title></svg>complete item</li></ul>";
    const svgBody = document.createElement("div");
    svgBody.innerHTML = withSvg;
    const svgText = svgBody.querySelector("li")!.childNodes[1];
    const svgRange = document.createRange();
    svgRange.setStart(svgText, 0);
    svgRange.setEnd(svgText, svgText.textContent!.length);
    expect(selectionMarkdown(svgRange, svgBody)).toBe("- complete item");

    const katexInList = '<ol><li><span class="katex"><span class="katex-mathml"><math><semantics><annotation encoding="application/x-tex">x^2</annotation></semantics></math></span><span class="katex-html">x^2</span></span> tail</li></ol>';
    const katexBody = document.createElement("div");
    katexBody.innerHTML = katexInList;
    const tailText = katexBody.querySelector("li")!.childNodes[1];
    const tailRange = document.createRange();
    tailRange.setStart(tailText, 1);
    tailRange.setEnd(tailText, tailText.textContent!.length);
    expect(selectionMarkdown(tailRange, katexBody)).toBe("tail");

    const tasks = '<ul><li><input type="checkbox" checked> ship fix</li><li><input type="checkbox"> follow up</li></ul>';
    const taskBody = document.createElement("div");
    taskBody.innerHTML = tasks;
    const checkedText = taskBody.querySelector("li:nth-child(1)")!.childNodes[1];
    const checkedFull = document.createRange();
    checkedFull.setStart(checkedText, 1);
    checkedFull.setEnd(checkedText, checkedText.textContent!.length);
    expect(selectionMarkdown(checkedFull, taskBody)).toBe("- [x] ship fix");

    const checkedPartial = document.createRange();
    checkedPartial.setStart(checkedText, 6);
    checkedPartial.setEnd(checkedText, checkedText.textContent!.length);
    expect(selectionMarkdown(checkedPartial, taskBody)).toBe("fix");

    const uncheckedText = taskBody.querySelector("li:nth-child(2)")!.childNodes[1];
    const uncheckedFull = document.createRange();
    uncheckedFull.setStart(uncheckedText, 1);
    uncheckedFull.setEnd(uncheckedText, uncheckedText.textContent!.length);
    expect(selectionMarkdown(uncheckedFull, taskBody)).toBe("- [ ] follow up");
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
