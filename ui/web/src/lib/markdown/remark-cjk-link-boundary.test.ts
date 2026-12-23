import type { PhrasingContent, Root } from "mdast";
import remarkGfm from "remark-gfm";
import remarkParse from "remark-parse";
import { unified } from "unified";
import { describe, expect, it } from "vitest";

import remarkCjkLinkBoundary from "./remark-cjk-link-boundary";

type ExpectedChild =
  | { type: "text"; value: string }
  | {
      type: "link";
      url: string;
      title: null;
      children: [{ type: "text"; value: string }];
    };

const text = (value: string): ExpectedChild => ({ type: "text", value });

const link = (url: string, value = url): ExpectedChild => ({
  type: "link",
  url,
  title: null,
  children: [{ type: "text", value }],
});

function paragraphChildren(markdown: string): PhrasingContent[] {
  const processor = unified()
    .use(remarkParse)
    .use(remarkGfm)
    .use(remarkCjkLinkBoundary);
  const tree = processor.runSync(processor.parse(markdown), markdown) as Root;
  if (tree.children.length !== 1) {
    throw new Error("Expected one paragraph");
  }
  const paragraph = tree.children[0];
  if (paragraph.type !== "paragraph") {
    throw new Error("Expected one paragraph");
  }
  return paragraph.children;
}

describe("remarkCjkLinkBoundary", () => {
  it("splits a literal link inside nested phrasing", () => {
    const children = paragraphChildren("*https://ip.sb\u4e2d\u6587*");

    expect(children).toMatchObject([
      {
        type: "emphasis",
        children: [link("https://ip.sb"), text("\u4e2d\u6587")],
      },
    ]);
  });

  it.each<{
    name: string;
    markdown: string;
    expected: ExpectedChild[];
  }>([
    {
      name: "splits at a fullwidth colon",
      markdown: "https://ip.sb\uff1a\u663e\u793a",
      expected: [link("https://ip.sb"), text("\uff1a\u663e\u793a")],
    },
    {
      name: "splits at Han text without intervening punctuation",
      markdown: "https://ip.sb\u4e2d\u6587",
      expected: [link("https://ip.sb"), text("\u4e2d\u6587")],
    },
    {
      name: "maps a www boundary past the inferred scheme",
      markdown: "www.ip.sb\uff1a\u663e\u793a",
      expected: [link("http://www.ip.sb", "www.ip.sb"), text("\uff1a\u663e\u793a")],
    },
    {
      name: "keeps an ASCII comma inside a path",
      markdown: "https://ip.sb/a,b",
      expected: [link("https://ip.sb/a,b")],
    },
    {
      name: "leaves an explicit link unchanged",
      markdown: "[\u70b9\u51fb](https://ip.sb\uff1a\u663e\u793a)",
      expected: [link("https://ip.sb\uff1a\u663e\u793a", "\u70b9\u51fb")],
    },
    {
      name: "continues walking after splitting an earlier link",
      markdown: "\u770b https://a.com\u3002 \u548c https://b.com",
      expected: [
        text("\u770b "),
        link("https://a.com"),
        text("\u3002 \u548c "),
        link("https://b.com"),
      ],
    },
  ])("$name", ({ markdown, expected }) => {
    const children = paragraphChildren(markdown);

    expect(children).toHaveLength(expected.length);
    expect(children).toMatchObject(expected);
  });
});
