import { describe, expect, it } from "vitest";

import { summarizeCode } from "./item-summary";

describe("summarizeCode", () => {
  it("absent sdk_calls shows no calls", () => {
    expect(summarizeCode(undefined)).toEqual({
      calls: [],
      totalCalls: 0,
    });
  });
});
