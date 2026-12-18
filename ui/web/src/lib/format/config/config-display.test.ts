import { describe, expect, it } from "vitest";

import {
  formatEffortDisplayName,
  formatHarnessDisplayName,
  titleCaseIdentifier,
} from "./config-display";

describe("titleCaseIdentifier", () => {
  it("splits snake_case and kebab-case into Title Case words", () => {
    expect(titleCaseIdentifier("claude_code")).toBe("Claude Code");
    expect(titleCaseIdentifier("extra_high")).toBe("Extra High");
    expect(titleCaseIdentifier("my-custom-value")).toBe("My Custom Value");
    expect(titleCaseIdentifier("  very_high  ")).toBe("Very High");
    expect(titleCaseIdentifier("")).toBe("");
    expect(titleCaseIdentifier("   ")).toBe("");
  });
});

describe("formatHarnessDisplayName", () => {
  it.each([
    ["meiva", "Meiva"],
    ["claude_code", "Claude Code"],
    ["codex", "Codex"],
    ["antigravity", "Antigravity"],
  ])("maps known harness %s to %s", (raw, display) => {
    expect(formatHarnessDisplayName(raw)).toBe(display);
  });

  it("falls back to Title Case for unknown future harnesses", () => {
    expect(formatHarnessDisplayName("kimi_code")).toBe("Kimi Code");
    expect(formatHarnessDisplayName("future-cli")).toBe("Future Cli");
    expect(formatHarnessDisplayName("")).toBe("");
  });
});

describe("formatEffortDisplayName", () => {
  it.each([
    ["none", "None"],
    ["minimal", "Minimal"],
    ["low", "Low"],
    ["medium", "Medium"],
    ["high", "High"],
    ["xhigh", "Extra High"],
    ["extra_high", "Extra High"],
    ["max", "Max"],
    ["ultra", "Ultra"],
  ])("maps known effort %s to %s", (raw, display) => {
    expect(formatEffortDisplayName(raw)).toBe(display);
  });

  it("falls back to Title Case for unknown future effort values", () => {
    expect(formatEffortDisplayName("very_high")).toBe("Very High");
    expect(formatEffortDisplayName("super-max")).toBe("Super Max");
    expect(formatEffortDisplayName("")).toBe("");
  });
});
