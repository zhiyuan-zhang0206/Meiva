import { describe, expect, it } from "vitest";
import { codeQuoteFromRange } from "./code-selection";

function buildCodeBlock(lines: readonly string[]): HTMLDivElement {
  const root = document.createElement("div");
  root.setAttribute("data-quote-code-body", "");
  lines.forEach((line, index) => {
    const row = document.createElement("div");
    row.setAttribute("data-line-number", String(index + 1));
    const gutter = document.createElement("span");
    gutter.className = "select-none";
    gutter.textContent = String(index + 1);
    const code = document.createElement("span");
    code.setAttribute("data-code-line", "");
    code.textContent = line;
    row.append(gutter, code);
    root.append(row);
  });
  return root;
}

describe("codeQuoteFromRange", () => {
  it("extracts a single line without gutter numbers and fences non-text languages", () => {
    const root = buildCodeBlock(["const a = 1;", "const b = 2;", "const c = 3;"]);
    const line2 = root.querySelector('[data-line-number="2"] [data-code-line]')!.firstChild!;
    const range = document.createRange();
    range.setStart(line2, 0);
    range.setEnd(line2, line2.textContent!.length);
    expect(codeQuoteFromRange(range, root, "typescript")).toEqual({
      text: "```typescript\nconst b = 2;\n```",
      lineRange: "L2",
    });
  });

  it("picks a fence longer than any backtick run in the selected code", () => {
    const root = buildCodeBlock(["s = '```python'", "print(s)"]);
    const first = root.querySelector('[data-line-number="1"] [data-code-line]')!.firstChild!;
    const second = root.querySelector('[data-line-number="2"] [data-code-line]')!.firstChild!;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(second, second.textContent!.length);
    expect(codeQuoteFromRange(range, root, "python")).toEqual({
      text: "````python\ns = '```python'\nprint(s)\n````",
      lineRange: "L1-L2",
    });
  });

  it("leaves plain text files unwrapped", () => {
    const root = buildCodeBlock(["first", "second"]);
    const first = root.querySelector('[data-line-number="1"] [data-code-line]')!.firstChild!;
    const second = root.querySelector('[data-line-number="2"] [data-code-line]')!.firstChild!;
    const range = document.createRange();
    range.setStart(first, 0);
    range.setEnd(second, 6);
    expect(codeQuoteFromRange(range, root, "text")).toEqual({
      text: "first\nsecond",
      lineRange: "L1-L2",
    });
  });

  it("handles triple-click selections whose end lands at offset 0 of the next line", () => {
    const root = buildCodeBlock(["alpha", "beta", "gamma"]);
    const line1 = root.querySelector('[data-line-number="1"] [data-code-line]')!.firstChild!;
    const line2Row = root.querySelector('[data-line-number="2"]')!;
    const range = document.createRange();
    range.setStart(line1, 0);
    range.setEnd(line2Row, 0);
    expect(codeQuoteFromRange(range, root, "python")).toEqual({
      text: "```python\nalpha\n```",
      lineRange: "L1",
    });
  });

  it("rejects collapsed selections and ranges touching excluded controls", () => {
    const root = buildCodeBlock(["alpha"]);
    const btn = document.createElement("button");
    btn.textContent = "Copy";
    root.append(btn);
    const range = document.createRange();
    range.selectNodeContents(btn);
    expect(codeQuoteFromRange(range, root, "python")).toBeNull();
    range.collapse(true);
    expect(codeQuoteFromRange(range, root, "python")).toBeNull();
  });
});
