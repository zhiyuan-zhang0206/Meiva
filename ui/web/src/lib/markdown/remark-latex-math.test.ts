import type { Element, Root as HastRoot } from "hast";
import type { Nodes, Root } from "mdast";
import rehypeKatex from "rehype-katex";
import remarkBreaks from "remark-breaks";
import remarkCjkFriendly from "remark-cjk-friendly";
import remarkGfm from "remark-gfm";
import remarkMath from "remark-math";
import remarkParse from "remark-parse";
import remarkRehype from "remark-rehype";
import { unified } from "unified";
import { describe, expect, it } from "vitest";

import { hasMathSyntax, isValidSingleDollarMath } from "./latex-math-guard";
import remarkDisplayMathRecovery from "./remark-display-math-recovery";
import remarkLatexMath from "./remark-latex-math";

function parseTree(markdown: string): Root {
  const processor = unified()
    .use(remarkParse)
    .use(remarkBreaks)
    .use(remarkGfm, { singleTilde: false })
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
    .use(remarkCjkFriendly)
    .use(remarkMath, { singleDollarTextMath: false })
    .use(remarkLatexMath)
    .use(remarkDisplayMathRecovery)
    .use(remarkRehype)
    .use(rehypeKatex);
  return processor.runSync(processor.parse(markdown), markdown);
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

function hasClass(element: Element, className: string): boolean {
  const value = element.properties.className;
  return Array.isArray(value) && value.includes(className);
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

describe("latex-math-guard", () => {
  it("detects dollar, LaTeX paren/bracket, and fenced math triggers", () => {
    expect(hasMathSyntax("plain prose [1] (2)")).toBe(false);
    expect(hasMathSyntax("inline $x$")).toBe(true);
    expect(hasMathSyntax("inline \\(x\\)")).toBe(true);
    expect(hasMathSyntax("display \\[x = 1\\]")).toBe(true);
    expect(hasMathSyntax("```math\nx^2\n```")).toBe(true);
  });

  it("allows nested braces inside \\text groups while rejecting outside CJK", () => {
    expect(isValidSingleDollarMath("\\text{\u6ee1\u8db3{\u6839}\u6761\u4ef6} + x^2")).toBe(true);
    expect(isValidSingleDollarMath("30 \u4e0a\u4e0b**\uff0c")).toBe(false);
    expect(isValidSingleDollarMath("A^{**}")).toBe(true);
    expect(isValidSingleDollarMath("30** and **")).toBe(false);
  });
});

describe("remarkLatexMath", () => {
  it("keeps currency ratios inside bold literal instead of pairing $ signs", () => {
    const tree = parseTree("\u5f53\u524d\u7528\u91cf **$0.51 / $40.00**\u3002");
    expect(collectByType(tree, "inlineMath")).toHaveLength(0);
    const strongs = collectByType(tree, "strong");
    expect(strongs).toHaveLength(1);
    expect(strongs[0].children).toMatchObject([{ type: "text", value: "$0.51 / $40.00" }]);
  });

  it("preserves bold delimiters across CJK currency pairs on the same line", () => {
    const cases = [
      {
        input: "11 \u6708\u5927\u6982\u7387\u843d\u5728 **$30 \u4e0a\u4e0b**\uff0c$40 \u8fd9\u6761\u63d0\u9192\u7ebf\u3002",
        expectedBold: "$30 \u4e0a\u4e0b",
      },
      {
        input: "10 \u6708\uff1aActions \u6bdb\u989d $23.11\uff0c\u5176\u4e2d **$22.61 \u662f\u5b58\u50a8**\uff1b\u5206\u949f\u6570\u6bdb\u989d $18.48\u3001\u5b9e\u6263 $0.48\u3002",
        expectedBold: "$22.61 \u662f\u5b58\u50a8",
      },
      {
        input: "11 \u6708\u5934\u4e09\u5929\uff1a\u6bdb\u989d $7.85\u3001\u5b9e\u6263 **$0.51**\uff0c\u540c\u6837\u5168\u662f\u5b58\u50a8\u3002",
        expectedBold: "$0.51",
      },
      {
        input: "\u73b0\u5728\u8ba1\u8d39\u5b58\u50a8\uff1a**\u5236\u54c1 13.54 GB\uff08\u2248$2.9/\u6708\uff09**\uff0c\u539f 51.7 GB\uff08\u2248$12.4/\u6708\uff09\u3002",
        expectedBold: "\u5236\u54c1 13.54 GB\uff08\u2248$2.9/\u6708\uff09",
      },
    ];

    for (const { input, expectedBold } of cases) {
      const tree = parseTree(input);
      expect(collectByType(tree, "inlineMath")).toHaveLength(0);
      const strongs = collectByType(tree, "strong");
      expect(strongs).toHaveLength(1);
      expect(strongs[0].children).toMatchObject([{ type: "text", value: expectedBold }]);
    }
  });

  it("handles currency and genuine single-dollar math in the same sentence", () => {
    const cjkMixed = parseTree("\u5355\u4ef7 **$30 \u4e0a\u4e0b**\uff0c\u590d\u6742\u5ea6\u662f $O(n^2)$\u3002");
    expect(collectByType(cjkMixed, "strong")[0]?.children).toMatchObject([
      { type: "text", value: "$30 \u4e0a\u4e0b" },
    ]);
    expect(collectByType(cjkMixed, "inlineMath")).toMatchObject([{ value: "O(n^2)" }]);

    const englishMixed = parseTree(
      "Compare **$30** and **$n$**, ($30) vs ($k + 1$), or $0.12, ~$14/mo ($O(1)$ overhead) at US$10/$20 and $1/dt$.",
    );
    const strongs = collectByType(englishMixed, "strong");
    expect(strongs).toHaveLength(2);
    expect(strongs[0].children).toMatchObject([{ type: "text", value: "$30" }]);
    expect(strongs[1].children).toMatchObject([{ type: "inlineMath", value: "n" }]);
    expect(collectByType(englishMixed, "inlineMath").map((node) => node.value)).toEqual([
      "n",
      "k + 1",
      "O(1)",
      "1/dt",
    ]);
  });

  it("supports escaped literal \\$ inside and adjacent to single-dollar math", () => {
    const tree = parseTree("Escaped \\$$x$ and $y$\\$ plus $\\text{cost } \\$5$.");
    expect(collectByType(tree, "inlineMath").map((node) => node.value)).toEqual([
      "x",
      "y",
      "\\text{cost } \\$5",
    ]);
  });

  it("parses \\(...\\) inline math and \\[...\\] display math while keeping \\[1\\] literal", () => {
    const inline = parseTree("Complexity is \\( O(n \\log n) \\) for \\(n \\ge 1\\).");
    expect(collectByType(inline, "inlineMath").map((node) => node.value.trim())).toEqual([
      "O(n \\log n)",
      "n \\ge 1",
    ]);

    const fenced = parseTree("Prose above:\n\\[\nx = 1\n- y\n\\]\nSee \\[1\\] and \\[non-null\\].");
    expect(collectByType(fenced, "math")).toMatchObject([{ value: "x = 1\n- y" }]);
    expect(collectByType(fenced, "inlineMath")).toHaveLength(0);

    const listIndented = parseTree("1. Item:\n   \\[\n   E = mc^2\n   \\]");
    expect(collectByType(listIndented, "math")).toMatchObject([{ value: "E = mc^2" }]);

    const glued = parseTree("\u7ed3\u679c\uff1a\n\\[E = mc^2\\]");
    expect(collectByType(glued, "math")).toMatchObject([{ value: "E = mc^2" }]);
  });

  it("parses multiline $$ blocks with content on opening and closing fence lines without swallowing following content (#9333)", () => {
    const markdown = [
      "Expand the square directly (using $\\mathbb{E}[\\epsilon]=0$, $\\mathbb{E}[\\epsilon^2]=1$):",
      "$$\\begin{aligned}",
      "\\mathbb{E}\\bigl[(g y - \\mu)^2\\bigr]",
      "&= \\mu^2\\,\\mathbb{E}\\Bigl[\\bigl((g - 1) + g\\sqrt{\\alpha}\\,\\epsilon\\bigr)^2\\Bigr] \\\\",
      "&= \\mu^2\\Bigl[(g - 1)^2 + g^2\\alpha\\Bigr]",
      "\\end{aligned}$$",
      "",
      "Differentiate with respect to $g$ and set to $0$:",
      "$$2(g - 1) + 2 g \\alpha = 0 \\implies \\boxed{g = \\frac{1}{1 + \\alpha}}$$",
      "",
      "*(See [train_v8_mdl_lm.py](file:///home/zzy/Othello/scripts/lm_transfer/train_v8_mdl_lm.py#L118).)*",
      "",
      "---",
      "",
      "### 3. Three key properties after multiplying by $g = \\frac{1}{1+\\alpha}$",
      "",
      "Subsequent prose paragraph.",
    ].join("\n");

    const tree = parseTree(markdown);
    const mathBlocks = collectByType(tree, "math");
    expect(mathBlocks).toHaveLength(2);
    expect(mathBlocks[0].meta).toBeNull();
    expect(mathBlocks[0].value).toBe(
      [
        "\\begin{aligned}",
        "\\mathbb{E}\\bigl[(g y - \\mu)^2\\bigr]",
        "&= \\mu^2\\,\\mathbb{E}\\Bigl[\\bigl((g - 1) + g\\sqrt{\\alpha}\\,\\epsilon\\bigr)^2\\Bigr] \\\\",
        "&= \\mu^2\\Bigl[(g - 1)^2 + g^2\\alpha\\Bigr]",
        "\\end{aligned}",
      ].join("\n"),
    );
    expect(mathBlocks[1].value).toBe(
      "2(g - 1) + 2 g \\alpha = 0 \\implies \\boxed{g = \\frac{1}{1 + \\alpha}}",
    );
    expect(collectByType(tree, "heading")).toHaveLength(1);
    expect(collectByType(tree, "thematicBreak")).toHaveLength(1);
    expect(collectByType(tree, "link")).toHaveLength(1);

    const hast = renderHast(markdown);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-display"))).toHaveLength(2);
    expect(collectHastElements(hast, (el) => el.tagName === "h3")).toHaveLength(1);
    expect(collectHastElements(hast, (el) => el.tagName === "a")).toHaveLength(1);
    expect(collectHastElements(hast, (el) => el.tagName === "p").length).toBeGreaterThanOrEqual(4);
  });

  it("supports all multiline $$ fence layouts, containers, trailing \\\\$$, and mixed single-line $$", () => {
    const expectedAligned = "\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}";
    const layouts = [
      "$$\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}$$\n\nAfter.",
      "$$ \\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned} $$\n\nAfter.",
      "$$\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}\n$$\n\nAfter.",
      "$$\n\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}$$\n\nAfter.",
      "$$\n\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}\n$$\n\nAfter.",
      "Prose above:\n$$\\begin{aligned}\na &= b \\\\\nc &= d\n\\end{aligned}$$\nProse below.",
    ];

    for (const input of layouts) {
      const tree = parseTree(input);
      expect(collectByType(tree, "math")).toMatchObject([{ value: expectedAligned }]);
      const hast = renderHast(input);
      expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
      expect(collectHastElements(hast, (el) => hasClass(el, "katex-display"))).toHaveLength(1);
    }

    const lineBreakBeforeClose = parseTree("$$a = b \\\\\nc = d \\\\$$\n\nNext.");
    expect(collectByType(lineBreakBeforeClose, "math")).toMatchObject([
      { value: "a = b \\\\\nc = d \\\\" },
    ]);
    expect(collectByType(lineBreakBeforeClose, "paragraph")).toHaveLength(1);

    const escapedDollarInside = parseTree("$$\\text{cost } \\$5 \\\\\n+ \\text{tax } \\$1$$\n\nNext.");
    expect(collectByType(escapedDollarInside, "math")).toMatchObject([
      { value: "\\text{cost } \\$5 \\\\\n+ \\text{tax } \\$1" },
    ]);

    const quoted = parseTree("> Intro:\n> $$\\begin{aligned}\n> a &= b\n> \\end{aligned}$$\n>\n> Quoted after.");
    expect(collectByType(quoted, "blockquote")).toHaveLength(1);
    expect(collectByType(quoted, "math")).toMatchObject([{ value: "\\begin{aligned}\na &= b\n\\end{aligned}" }]);
    expect(collectByType(quoted, "paragraph")).toHaveLength(2);

    const inList = parseTree("1. Step:\n   $$\\begin{aligned}\n   a &= b\n   \\end{aligned}$$\n   List after.");
    expect(collectByType(inList, "list")).toHaveLength(1);
    expect(collectByType(inList, "math")).toMatchObject([{ value: "\\begin{aligned}\na &= b\n\\end{aligned}" }]);
    expect(collectByType(inList, "paragraph")).toHaveLength(2);

    const twoOnOneLine = parseTree("$$a = 1$$ and $$b = 2$$\n\nNext.");
    expect(collectByType(twoOnOneLine, "math").map((node) => node.value)).toEqual(["a = 1", "b = 2"]);
    expect(collectByType(twoOnOneLine, "paragraph")).toHaveLength(2);

    const trailingCjk = parseTree("$$x = 1$$\uff0c\u5176\u4e2d $x$ \u662f\u53d8\u91cf\u3002");
    expect(collectByType(trailingCjk, "math")).toMatchObject([{ value: "x = 1" }]);
    expect(collectByType(trailingCjk, "inlineMath")).toMatchObject([{ value: "x" }]);
    expect(collectByType(trailingCjk, "paragraph")).toHaveLength(1);

    const singleDollarOnOpener = parseTree("$$ is a marker, while $x$ is math.\n\nNext paragraph.");
    expect(collectByType(singleDollarOnOpener, "math")).toHaveLength(0);
    expect(collectByType(singleDollarOnOpener, "inlineMath")).toMatchObject([{ value: "x" }]);
    expect(collectByType(singleDollarOnOpener, "paragraph")).toHaveLength(2);
  });

  it("leaves fenced code blocks, indented code blocks, inline code, and escaped \\$$ untouched", () => {
    const markdown = [
      "```markdown",
      "$$\\begin{aligned}",
      "a &= b",
      "\\end{aligned}$$",
      "```",
      "",
      "~~~latex",
      "$$\\begin{aligned}",
      "c &= d",
      "\\end{aligned}$$",
      "~~~",
      "",
      "    $$\\begin{aligned}",
      "    e &= f",
      "    \\end{aligned}$$",
      "",
      "Inline `$$\\begin{aligned} g &= h \\end{aligned}$$` stays literal.",
      "",
      "\\$$\\begin{aligned}",
      "not math",
    ].join("\n");

    const tree = parseTree(markdown);
    expect(collectByType(tree, "math")).toHaveLength(0);
    expect(collectByType(tree, "inlineMath")).toHaveLength(0);
    expect(collectByType(tree, "code")).toHaveLength(3);
    expect(collectByType(tree, "inlineCode")).toMatchObject([
      { value: "$$\\begin{aligned} g &= h \\end{aligned}$$" },
    ]);

    const hast = renderHast(markdown);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex"))).toHaveLength(0);
    expect(collectHastElements(hast, (el) => hasClass(el, "katex-error"))).toHaveLength(0);
  });
});
