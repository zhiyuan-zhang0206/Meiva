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

const AGENT_6942_H31818264_1 = [
  "Gate 3 Phase A\uff08V9-Minimal \u4e3b\u5019\u9009\u5168\u90e8 3 \u4e2a\u7b49\u66dd\u5149\u7ec8\u6001\uff09\u7684**\u672c\u5730 `$0.00` RTX 4060 \u5b8c\u6574\u56db\u8f74\u8bc4\u4f30\u4e0e\u771f\u5b9e EOS \u6545\u4e8b\u914d\u5bf9\u8bca\u65ad\u5df2\u5168\u90e8\u5b8c\u6210**\uff0c\u7ed3\u679c\u5df2\u843d\u76d8\u81f3 [v9_arm1_paired_diag.json](file:///home/zzy/Othello/outputs/lm_transfer/evals/v9_minimal_gate3/v9_arm1_paired_diag.json) \u53ca\u4e09\u4efd `*_unified.json`\uff08Velda \u7d2f\u8ba1\u4ec5\u8017 **`$2.46`** \u4e14\u5df2\u5f52\u96f6 `No sessions found`\uff0c`sealed_test_forwards = 0`\uff0c`mask_leaks = 0`\uff0c`NullFP = 0/40`\uff09\u3002",
  "",
  "### \u6838\u5fc3\u56db\u8f74\u5bf9\u7167\uff08\u5168\u90e8 `15,258` \u6b65 / `998.0M` tok \u7b49\u66dd\u5149\uff09",
  "| \u6a21\u578b | `blocks_2d` (`attn/mlp`) | `eval64` PPL | `L0` | `M1 |V*|` | `M2 zero` med `E_t` | `Eval2` `MeanF1 / fwF1 / ABC% / ExBool%` | Axis 4 (`pronoun / ioi / neg`) |",
  "|---|---:|---:|---:|---:|---:|---|---|",
  "| **Dense-WSD** | `100.0%` | `3.1044` | `874.9` | `14,149` | `4,058,181` | `0.1636 / 0.1723 / 0.68% / 0.00%` | **3/3** (`ioi` PASS) |",
  "| **V8.1 `pol_0.00015`** | `41.77%` (`68/29`) | `3.6874` | `20.20` | `5,060` | `71,349` (`57×`) | `0.1230 / 0.5000 / 7.22% / 0.76%` | 2/3 (`ioi 0.301 / 84.8%`) |",
  "| **V8.1 `pol_0.0004`** | `41.77%` (`68/29`) | `3.7201` | `18.32` | `4,833` | `67,322` (`60×`) | `0.1210 / 0.5298 / 7.44% / 0.77%` | 2/3 (`ioi 0.314 / 85.0%`) |",
  "| **`v9_decay_d4177`** | **`43.77%`** (`92/20`) | **`3.6754`** | **`6.05`** | **`3,027`** | **`30,778`** (`132×`) | `0.1200 / 0.4339 / 8.20% / 1.77%` | 2/3 (`ioi 0.277 / 88.9%`) |",
  "| **`v9_decay_d2800`** | **`30.00%`** (`69/10`) | `3.7510` | **`4.94`** | **`1,548`** | **`13,090`** (`310×`) | `0.1301 / 0.4447 / 9.41% / 2.58%` | 2/3 (`ioi 0.322 / 85.9%`) |",
  "| **`v9_arm1_main`** | **`20.59%`** (`51/5.2`) | `3.8653` | **`4.02`** | **`712`** | **`7,414`** (**`547×`**) | `0.1419 / 0.4552 / 10.18% / 2.99%` | 2/3 (`ioi 0.383 / 82.4%`) |",
  "",
  "### \u5173\u952e\u7ed3\u8bba\u4e0e\u74f6\u9888\u5b9a\u4f4d",
  "1. **\u663e\u8457\u7a81\u7834**\uff1a\u5728\u540c\u5bc6\u5ea6\u6863\uff08`43.77%`\uff09\u4e0b\uff0c`v9_decay_d4177` \u7684 `eval64/tsv128 PPL` \u5747\u4f18\u4e8e\u4e24\u7248 V8.1\uff08\u76f8\u5bf9 `pol_0.0004` \u663e\u8457\u4f4e `-0.0174b`\uff09\uff0c`M1 |V*|` \u7f29\u5c0f `1.6×–1.7×`\uff0c`M2` \u7f29\u5c0f `2.2×–3.2×`\uff0c`ExBool%` \u63d0\u5347 `2.3×–3.9×`\uff0c\u6ce8\u610f\u529b\u5934\u5168\u90e8\u4fdd\u6301 `EffSupp ≥ 2.05`\uff08\u65e0\u5f02\u5e38\u7a84\u5934\uff09\uff0c`ioi` \u51c6\u786e\u7387\u4e5f\u4ece `84.8%` \u63d0\u5347\u81f3 `88.9%`\u3002",
  "2. **\u672a\u8fbe\u9884\u6ce8\u518c\u76ee\u6807\u7684\u5355\u4e00\u6839\u56e0**\uff1a**`--lambda-node 2.2e-3` \u5bf9\u7ebf\u6027 `L0` \u60e9\u7f5a\u8fc7\u91cd\uff08\u91cd\u7ea6 `5×–8×`\uff09**\uff0c\u5c06\u4e09\u7ec8\u6001\u603b `L0` \u538b\u81f3 `4.0–6.0`\uff08\u8fdc\u4f4e\u4e8e\u76ee\u6807\u533a\u95f4 `[25, 60]`\uff09\uff0c\u5e76\u628a\u4e2d\u5c42 `L4/L5/L6` \u538b\u9965\u997f\u81f3\u6bcf token \u4ec5 `0.11–0.24` \u4e2a\u6d3b\u8dc3\u795e\u7ecf\u5143\uff0c\u5bfc\u81f4\uff1a① `Eval2 fwF1`\uff08`0.434` vs `0.500`\uff09\u4e0e\u4e0a\u4e0b\u6587\u7279\u5f81\u5f97\u5206\u504f\u4f4e\uff1b② \u6574\u4f53 PPL \u505c\u5728 `3.67–3.87` \u800c\u672a\u7834 `≤ 3.41` \u91cc\u7a0b\u7891\uff1b③ `ioi` \u505c\u5728 `0.277` \u5c1a\u672a\u8fc7 `≤ 0.15`\u3002",
  "",
  "\u5df2\u5c06\u5b8c\u6574\u56db\u8f74\u8bc4\u4f30\u53d1\u5f80\u5ba1\u7a3f\u65b9\uff0c\u5efa\u8bae\u5728\u5c55\u5f00 Phase B \u5176\u4f59 4 \u81c2\u524d\uff0c\u5148\u82b1\u7ea6 `25 \u5206\u949f / $1.50` \u590d\u7528\u5df2\u6709\u7684 1,500 \u6b65\u5171\u4eab Warmup \u8865\u8dd1 1 \u6761\u4e0b\u8c03 `--lambda-node` \u81f3\u7ea6 `3.0e-4` \u7684\u6821\u51c6\u7248\uff08\u628a `L0` \u653e\u56de `[25, 60]` \u751c\u70b9\u5e76\u51b2\u51fb `PPL ≤ 3.41`\u3001`fwF1` \u4e0e `IOI 3/3` \u5168\u8fc7\u7ebf\uff09\uff0c\u5f85\u5ba1\u7a3f\u65b9\u786e\u8ba4\u540e\u7acb\u5373\u63a8\u8fdb\uff08\u542f\u52a8\u524d\u4f1a\u5148\u63a2\u6d4b\u4e00\u6b21 Colab \u662f\u5426\u5df2\u6062\u590d\uff09\u3002",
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
  it("parses the exact #6942 h31818264.1 payload into an 8-column, 6-body-row table with literal M1 |V*|", () => {
    const tree = parseTree(AGENT_6942_H31818264_1);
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

    const hast = renderHast(AGENT_6942_H31818264_1);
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
      "| $0.00 | $2.46 | ok |",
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
    expect(rows[1]).toEqual(["$0.00", "$2.46", "ok"]);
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
