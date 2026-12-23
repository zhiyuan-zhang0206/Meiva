import type { Element, Root as HastRoot } from "hast";
import type { Nodes, Root, Table } from "mdast";
import rehypeKatex from "rehype-katex";
import remarkBreaks from "remark-breaks";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkParse from "remark-parse";
import remarkRehype from "remark-rehype";
import { unified } from "unified";
import { describe, expect, it } from "vitest";

import remarkDisplayMathRecovery from "./remark-display-math-recovery";
import remarkGfmTablePipes from "./remark-gfm-table-pipes";
import remarkLatexMath from "./remark-latex-math";

const COMPARISON_REPLY = [
  "\u6728\u7bb1\u6e05\u5355\uff08\u4e00\u5171 6 \u79cd\uff09\u7684**\u6837\u54c1 `$0.00` \u767b\u8bb0\u5df2\u5168\u90e8\u5b8c\u6210**\uff0c\u7ed3\u679c\u5728 [boxes.json](file:///home/user/project/boxes.json) \u53ca\u4e09\u4efd `*_list.json`\uff08\u8fd0\u8d39 **`$3.75`**\uff0c`missing = 0`\uff0c`broken = 0/12`\uff09\u3002",
  "",
  "### \u5bf9\u7167\u8868\uff08\u5168\u90e8 `6` \u79cd\uff09",
  "| \u79cd\u7c7b | `fill` (`in/out`) | `len` cm | `kg` | `M1 |V*|` | `sum` max `T` | `Lid` `a / b / c% / d%` | Checks (`lid / hinge / lock`) |",
  "|---|---:|---:|---:|---:|---:|---|---|",
  "| **Plain** | `38.8%` | `16.2` | `6.21` | `2,186` | `80,239` | `0.2 / 1.2 / 18.3% / 1.1%` | **3/3** (`lid` PASS) |",
  "| **Oak `box_1`** | `17.6%` (`63/6`) | `18.7` | `5.41` | `1,968` | `84,115` (`5×`) | `1.9 / 1.3 / 12.1% / 0.3%` | 2/3 (`lid 1.8 / 34%`) |",
  "| **Oak `box_2`** | `14.1%` (`27/20`) | `23.7` | `5.33` | `6,054` | `83,434` (`28×`) | `1.4 / 0.2 / 11.9% / 0.9%` | 0/3 (`lid 2.1 / 24%`) |",
  "| **`pine_a7`** | **`60.2%`** (`89/15`) | **`25.9`** | **`5.25`** | **`6,146`** | **`71,027`** (`20×`) | `1.8 / 0.7 / 5.7% / 0.9%` | 0/3 (`lid 1.2 / 39%`) |",
  "| **`pine_b3`** | **`56.7%`** (`53/30`) | **`20.1`** | **`8.84`** | **`2,934`** | **`77,100`** (`15×`) | `0.3 / 0.7 / 18.7% / 2.1%` | 2/3 (`lid 1.2 / 55%`) |",
  "| **`pine_main`** | **`61.0%`** (`50/23`) | **`31.5`** | **`5.75`** | **`8,474`** | **`19,012`** (`28×`) | `0.2 / 0.5 / 14.2% / 0.3%` | 2/3 (`lid 2.4 / 61%`) |",
  "",
  "### \u8bf4\u660e",
  "1. **\u5927\u5c0f**\uff1a`pine_a7` \u7684 `len/kg` \u548c\u53e6\u5916\u4e24\u79cd\u4e0d\u540c\uff0c`M1 |V*|` \u53ea\u662f\u5217\u540d\uff0c`T ≥ 7`\u3002",
  "2. **\u8fd8\u5dee\u4ec0\u4e48**\uff1a**`--lid-size 9` \u592a\u5927\uff08\u591a\u4e86 `2×–3×`\uff09**\uff0c\u8981\u6539\u6210 `7`\uff08\u8303\u56f4 `[6, 8]`\uff09\uff0c\u6240\u4ee5\uff1a① `Lid b`\uff08`11` vs `12`\uff09\u91cd\u5199\uff1b② \u957f\u5ea6\u5199 `≤ 40`\u3002",
  "",
  "\u4e0b\u4e00\u6b65\u82b1 `10 \u5206\u949f / $4.75` \u91cd\u65b0\u767b\u8bb0\uff08\u76ee\u6807 `len ≤ 40`\uff09\u3002",
].join("\n");

function parseTree(markdown: string): Root {
  const processor = unified()
    .use(remarkParse)
    .use(remarkBreaks)
    .use(remarkGfm, { singleTilde: false })
    .use(remarkGfmTablePipes)
    .use(remarkCjkFriendly)
    .use(remarkMath, { singleDollarTextMath: false })
    .use(remarkLatexMath)
    .use(remarkDisplayMathRecovery);
  return processor.runSync(processor.parse(markdown), markdown) as Root;
}

function renderHast(markdown: string): HastRoot {
  const processor = unified()
    .use(remarkParse)
    .use(remarkBreaks)
    .use(remarkGfm, { singleTilde: false })
    .use(remarkGfmTablePipes)
    .use(remarkCjkFriendly)
    .use(remarkMath, { singleDollarTextMath: false })
    .use(remarkLatexMath)
    .use(remarkDisplayMathRecovery)
    .use(remarkRehype)
    .use(rehypeKatex);
  return processor.runSync(processor.parse(markdown), markdown);
}

function collectByType<T extends Nodes["type"]>(
  node: Root | Nodes,
  type: T,
): Extract<Nodes, { type: T }>[] {
  const out: Extract<Nodes, { type: T }>[] = [];
  const visit = (current: Root | Nodes): void => {
    if (current.type === type) {
      out.push(current as Extract<Nodes, { type: T }>);
    }
    if ("children" in current) {
      for (const child of current.children) visit(child);
    }
  };
  visit(node);
  return out;
}

function collectHastElements(
  root: HastRoot | Element,
  predicate: (element: Element) => boolean,
): Element[] {
  const out: Element[] = [];
  const visit = (node: HastRoot | Element): void => {
    if (node.type === "element" && predicate(node)) {
      out.push(node);
    }
    if ("children" in node) {
      for (const child of node.children) {
        if (child.type === "element") visit(child);
      }
    }
  };
  visit(root);
  return out;
}

function hastText(node: HastRoot | Element): string {
  let out = "";
  const visit = (current: HastRoot | Element): void => {
    for (const child of current.children) {
      if (child.type === "text") out += child.value;
      else if (child.type === "element") visit(child);
    }
  };
  visit(node);
  return out;
}

function hasClass(element: Element, className: string): boolean {
  const value = element.properties.className;
  return Array.isArray(value) && value.includes(className);
}

function cellTexts(table: Table): string[][] {
  return table.children.map((row) =>
    row.children.map((cell) => {
      let out = "";
      const visit = (node: Nodes): void => {
        if ("value" in node && typeof node.value === "string") {
          out += node.value;
        } else if ("children" in node) {
          for (const child of node.children) visit(child);
        }
      };
      for (const child of cell.children) visit(child);
      return out;
    }),
  );
}

describe("remarkGfmTablePipes", () => {
  it("parses a long comparison reply into an 8-column, 6-body-row table with literal M1 |V*|", () => {
    const tree = parseTree(COMPARISON_REPLY);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(1);
    const table = tables[0];
    expect(table.align).toEqual([null, "right", "right", "right", "right", "right", null, null]);
    expect(table.children).toHaveLength(7);
    expect(table.children[0].children).toHaveLength(8);
    expect(collectByType(table.children[0].children[4], "inlineCode")).toMatchObject([
      { value: "M1 |V*|" },
    ]);
    for (const bodyRow of table.children.slice(1)) {
      expect(bodyRow.children).toHaveLength(8);
    }

    const hast = renderHast(COMPARISON_REPLY);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
    const ths = collectHastElements(hast, (el) => el.tagName === "th");
    expect(ths).toHaveLength(8);
    const fifthThCode = collectHastElements(ths[4], (el) => el.tagName === "code");
    expect(fifthThCode).toHaveLength(1);
    expect(hastText(fifthThCode[0])).toBe("M1 |V*|");
    const tbody = collectHastElements(hast, (el) => el.tagName === "tbody");
    expect(tbody).toHaveLength(1);
    expect(collectHastElements(tbody[0], (el) => el.tagName === "tr")).toHaveLength(6);
  });

  it("preserves unescaped pipes inside inline code spans in headers and body cells", () => {
    const markdown = [
      "| Kind | `A | B` | `` `C | D` `` |",
      "|---|---|---|",
      "| single | `x | y` | ``a | b`` |",
      "| escaped | `a \\| b` | `tail\\` |",
    ].join("\n");

    const tree = parseTree(markdown);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(1);
    expect(cellTexts(tables[0])).toEqual([
      ["Kind", "A | B", "`C | D`"],
      ["single", "x | y", "a | b"],
      ["escaped", "a | b", "tail\\"],
    ]);

    const outerless = ["Col A | `M1 |V*|`", "---|---", "1 | `a | b`"].join("\n");
    const outerlessTables = collectByType(parseTree(outerless), "table");
    expect(outerlessTables).toHaveLength(1);
    expect(cellTexts(outerlessTables[0])).toEqual([
      ["Col A", "M1 |V*|"],
      ["1", "a | b"],
    ]);
  });

  it("preserves unescaped pipes inside inline math ($...$, $$...$$, \\(...\\)) without corrupting single bars to norms", () => {
    const markdown = [
      "| Label | Formula |",
      "|---|---|",
      "| Card | $|V^*|$ |",
      "| Cond | $P(A | B)$ |",
      "| Paren | \\(|x|\\) |",
      "| Norm | $\\|x\\|$ |",
      "| Div | $2 | n$ |",
      "| Pipe | $|$ |",
      "| Bra | $\\langle \\psi |$ |",
      "| Eval | $f(x)|_{x=0}$ |",
      "| Set | $\\{x \\in \\mathbb{R} | x > 0\\}$ |",
      "| Double | $$|V^*|$$ |",
      "| CJK | $|V^*|$\u503c |",
      "| Bold | **$|V^*|$** |",
      "| EscapedDollar | \\$$|V^*|$ |",
    ].join("\n");

    const tree = parseTree(markdown);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(1);
    expect(tables[0].children).toHaveLength(14);
    for (const row of tables[0].children) {
      expect(row.children).toHaveLength(2);
    }

    const mathValues = collectByType(tables[0], "inlineMath").map((node) => node.value);
    expect(mathValues).toEqual([
      "|V^*|",
      "P(A | B)",
      "|x|",
      "\\|x\\|",
      "2 | n",
      "|",
      "\\langle \\psi |",
      "f(x)|_{x=0}",
      "\\{x \\in \\mathbb{R} | x > 0\\}",
      "|V^*|",
      "|V^*|",
      "|V^*|",
      "|V^*|",
    ]);

    const hast = renderHast(markdown);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
    const rows = collectHastElements(hast, (el) => el.tagName === "tr").slice(1);
    const cardRowText = hastText(rows[0]);
    const normRowText = hastText(rows[3]);
    expect(cardRowText).not.toContain("∥");
    expect(normRowText).toContain("∥");
  });

  it("never misparses currency cells across pipes as a single math span", () => {
    const markdown = [
      "| A | B | C |",
      "|---|---|---|",
      "| $0.00 | $3.75 | ok |",
      "| $10 | $20 | $30 |",
      "|$10|$20|tight|",
      "| $10 | $x$ | mixed |",
      "|$10|$x$|tight-mixed|",
      "| $10 | ($x$) | parens |",
      "| Cost $10 | Formula ($\\alpha$) | prose-parens |",
      "| $10 | **$\\alpha$** | bold |",
      "| $10 | *$\\alpha$* | italic |",
      "| $10 | a=$\\alpha$ | eq |",
      "| $10 | $20 | $|V^*|$ |",
      "| $(x)$ | ($y$) | adjacent-math |",
    ].join("\n");

    const tree = parseTree(markdown);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(1);
    expect(tables[0].children).toHaveLength(13);
    for (const row of tables[0].children) {
      expect(row.children).toHaveLength(3);
    }

    const rows = cellTexts(tables[0]);
    expect(rows[1]).toEqual(["$0.00", "$3.75", "ok"]);
    expect(rows[2]).toEqual(["$10", "$20", "$30"]);
    expect(rows[3]).toEqual(["$10", "$20", "tight"]);
    expect(rows[4]).toEqual(["$10", "x", "mixed"]);
    expect(rows[5]).toEqual(["$10", "x", "tight-mixed"]);
    expect(rows[6]).toEqual(["$10", "(x)", "parens"]);
    expect(rows[7]).toEqual(["Cost $10", "Formula (\\alpha)", "prose-parens"]);
    expect(rows[8]).toEqual(["$10", "\\alpha", "bold"]);
    expect(rows[9]).toEqual(["$10", "\\alpha", "italic"]);
    expect(rows[10]).toEqual(["$10", "a=\\alpha", "eq"]);
    expect(rows[11]).toEqual(["$10", "$20", "|V^*|"]);
    expect(rows[12]).toEqual(["(x)", "(y)", "adjacent-math"]);

    const hast = renderHast(markdown);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
  });

  it("handles unclosed spans and escaped delimiters without swallowing adjacent cells", () => {
    const markdown = [
      "| Col 1 | Col 2 |",
      "|---|---|",
      "| `unclosed | next cell |",
      "| ``unclosed | next cell |",
      "| \\`not code | next cell |",
      "| \\$not math | next cell$ |",
      "| \\(unclosed | next cell |",
      "| \\\\(|x|\\) | right |",
      "| literal \\\\| split |",
    ].join("\n");

    const tree = parseTree(markdown);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(1);
    expect(tables[0].children).toHaveLength(8);
    expect(cellTexts(tables[0])).toEqual([
      ["Col 1", "Col 2"],
      ["`unclosed", "next cell"],
      ["``unclosed", "next cell"],
      ["`not code", "next cell"],
      ["$not math", "next cell$"],
      ["(unclosed", "next cell"],
      ["\\(", "x", ")", "right"],
      ["literal \\", "split"],
    ]);
  });

  it("leaves fenced code blocks, indented code blocks, and non-table prose untouched", () => {
    const markdown = [
      "Prose line | not a table `a | b` | $|x|$ |",
      "",
      "```markdown",
      "| A | `x | y` |",
      "|---|---|",
      "| 1 | $|V^*|$ |",
      "```",
      "",
      "~~~text",
      "| A | `x | y` |",
      "|---|---|",
      "~~~",
      "",
      "    | A | `x | y` |",
      "    |---|---|",
    ].join("\n");

    const tree = parseTree(markdown);
    expect(collectByType(tree, "table")).toHaveLength(0);
    const codes = collectByType(tree, "code");
    expect(codes).toHaveLength(3);
    expect(codes[0].value).toContain("| A | `x | y` |");
    expect(codes[1].value).toContain("| A | `x | y` |");
    expect(codes[2].value).toContain("| A | `x | y` |");
    expect(collectByType(tree, "inlineCode")).toMatchObject([{ value: "a | b" }]);
    expect(collectByType(tree, "inlineMath")).toMatchObject([{ value: "|x|" }]);
  });

  it("supports tables inside blockquotes and lists, and keeps standard GFM tables unchanged", () => {
    const markdown = [
      "> | A | `x | y` |",
      "> |---|---:|",
      "> | 1 | $|a | b|$ |",
      "",
      "- | Key | Value |",
      "  |---|---|",
      "  | link | [doc](https://example.com) and **bold** and *italic* |",
    ].join("\n");

    const tree = parseTree(markdown);
    const tables = collectByType(tree, "table");
    expect(tables).toHaveLength(2);
    expect(tables[0].align).toEqual([null, "right"]);
    expect(cellTexts(tables[0])).toEqual([
      ["A", "x | y"],
      ["1", "|a | b|"],
    ]);
    expect(collectByType(tree, "blockquote")).toHaveLength(1);
    expect(collectByType(tree, "list")).toHaveLength(1);
    expect(collectByType(tables[1], "link")).toMatchObject([{ url: "https://example.com" }]);
    expect(collectByType(tables[1], "strong")).toHaveLength(1);
    expect(collectByType(tables[1], "emphasis")).toHaveLength(1);
  });
});
