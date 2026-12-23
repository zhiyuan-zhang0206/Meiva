import { describe, expect, it } from "vitest";

import { formatTokens, formatTokensCompact } from "./format-number";

describe("formatTokens (breakdown precision)", () => {
  it("stays raw below 1k and scales k / M below a billion", () => {
    expect(formatTokens(940)).toBe("940");
    expect(formatTokens(26_300)).toBe("26.3k");
    expect(formatTokens(1_000_000)).toBe("1.00M");
  });

});

describe("formatTokensCompact (compact precision)", () => {
  it("stays raw below 1k and scales k / M below a billion", () => {
    expect(formatTokensCompact(820)).toBe("820");
    expect(formatTokensCompact(1_234)).toBe("1.2k");
    expect(formatTokensCompact(3_400_000)).toBe("3.4M");
  });

});
