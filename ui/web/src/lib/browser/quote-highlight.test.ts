import { describe, expect, it } from "vitest";

import { quoteLineBounds } from "./quote-highlight";

describe("quote highlight lines", () => {
  it("fills the padding between text runs on the same visual line", () => {
    expect(quoteLineBounds([
      { top: 23, bottom: 38, left: 130, right: 141 },
      { top: 20, bottom: 40, left: 70, right: 110 },
      { top: 22, bottom: 39, left: 33, right: 65 },
    ])).toEqual([{ top: 20, bottom: 40, left: 33, right: 141 }]);
  });

  it("keeps wrapped lines separate with the actual start and end of each line", () => {
    expect(quoteLineBounds([
      { top: 40, bottom: 56, left: 10, right: 33 },
      { top: 18, bottom: 36, left: 103, right: 180 },
      { top: 18, bottom: 36, left: 80, right: 95 },
      { top: 56, bottom: 72, left: 10, right: 100 },
      { top: 40, bottom: 56, left: 61, right: 61 },
      { top: 34, bottom: 34, left: 10, right: 210 },
    ])).toEqual([
      { top: 18, bottom: 36, left: 80, right: 180 },
      { top: 40, bottom: 56, left: 10, right: 33 },
      { top: 56, bottom: 72, left: 10, right: 100 },
    ]);
  });
});
