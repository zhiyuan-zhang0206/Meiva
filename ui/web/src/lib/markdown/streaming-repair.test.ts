// meiva:link ui/web/src/docs/frontend-components/timeline-view/stream-reveal.md

import { describe, expect, it } from "vitest";

import { repairStreamingMarkdown as repair } from "./streaming-repair";

describe("repairStreamingMarkdown", () => {
  it.each([
    ["open bold is closed", "a **bo", "a **bo**"],
    ["snake_case is not emphasis", "call snake_case_name now", "call snake_case_name now"],
    ["open inline code is closed", "run `ls -", "run `ls -`"],
    ["partial link destination keeps only the label", "see [docs](https://exa", "see docs"],
    ["a closed paragraph is not repaired by a later open one", "**done**\n\nnext *it", "**done**\n\nnext *it*"],
    ["unclosed fence is left to the renderer", "```py\nx = **2", "```py\nx = **2"],
  ])("%s", (_name, input, expected) => {
    expect(repair(input)).toBe(expected);
  });

  it("never throws on every prefix of a mixed document", () => {
    const doc = "## T\n\n1. **a** and `b` [c](http://d_e)\n\n```py\nx=1\n```\n\n~~s~~ *i* __b__ _u_ \u4e2d\u6587**\u7c97**\n";
    for (let n = 0; n <= doc.length; n++) expect(() => repair(doc.slice(0, n))).not.toThrow();
  });
});
