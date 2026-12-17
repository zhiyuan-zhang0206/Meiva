import { describe, expect, it } from "vitest";

import {
  modelLabel,
  normalizeModelId,
  providerLabel,
  reasoningEffortLabel,
} from "./models";

describe("providerLabel", () => {
  it("uses the conventional display name for a known provider", () => {
    expect(providerLabel("deepseek")).toBe("DeepSeek");
    expect(providerLabel("gpt")).toBe("GPT");
    expect(providerLabel("mimo")).toBe("MiMo");
    expect(providerLabel("glm")).toBe("GLM");
  });

  it("falls back to capitalizing an unrecognized provider", () => {
    expect(providerLabel("newprovider")).toBe("Newprovider");
  });

  it("handles an empty string without throwing", () => {
    expect(providerLabel("")).toBe("");
  });
});

describe("normalizeModelId", () => {
  it.each([
    ["claude-fable-5-2[1m]", "claude-fable-5-2"],
    ["claude-fable-5-2[1M]", "claude-fable-5-2"],
    [" claude-fable-5-2 ", "claude-fable-5-2"],
    ["claude-fable-5-2", "claude-fable-5-2"],
    ["gpt-6.1-sol", "gpt-6.1-sol"],
  ])("names %s by its canonical ID %s", (raw, canonical) => {
    expect(normalizeModelId(raw)).toBe(canonical);
  });
});

describe("readable execution labels", () => {
  it.each([
    ["gemini-4-argon", "Gemini 4 Argon"],
    ["gemini-4-carbon", "Gemini 4 Carbon"],
    ["gemini-4-hydrogen", "Gemini 4 Hydrogen"],
    ["claude-fable-5-1", "Claude Fable 5.1"],
    ["claude-fable-5-2", "Claude Fable 5.2"],
    ["claude-fable-5-2[1m]", "Claude Fable 5.2"],
    ["claude-fable-5-2[1M]", "Claude Fable 5.2"],
    ["claude-fable-5-2-fast", "Claude Fable 5.2 Fast"],
    ["gpt-6.1-sol", "GPT 6.1 Sol"],
    ["gpt-6.1-sol-fast", "GPT 6.1 Sol Fast"],
    ["claude-haiku-4-5-20251001", "Claude Haiku 4.5 20251001"],
    ["deepseek-v4-pro", "DeepSeek V4 Pro"],
    ["gpt-oss-120b", "GPT OSS 120B"],
    ["custom-model", "Custom Model"],
  ])("formats %s without requiring a model roster", (id, label) => {
    expect(modelLabel(id)).toBe(label);
  });

  it("formats effort without changing its wire value", () => {
    expect(reasoningEffortLabel("none")).toBe("None");
    expect(reasoningEffortLabel("minimal")).toBe("Minimal");
    expect(reasoningEffortLabel("low")).toBe("Low");
    expect(reasoningEffortLabel("medium")).toBe("Medium");
    expect(reasoningEffortLabel("high")).toBe("High");
    expect(reasoningEffortLabel("xhigh")).toBe("Extra High");
    expect(reasoningEffortLabel("extra_high")).toBe("Extra High");
    expect(reasoningEffortLabel("max")).toBe("Max");
    expect(reasoningEffortLabel("ultra")).toBe("Ultra");
    expect(reasoningEffortLabel("very_high")).toBe("Very High");
  });
});
