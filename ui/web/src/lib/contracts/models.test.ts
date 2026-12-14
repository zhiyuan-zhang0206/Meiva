import { describe, expect, it } from "vitest";

import {
  groupedModels,
  isSuperseded,
  modelLabel,
  normalizeModelId,
  providerLabel,
  reasoningEffortLabel,
} from "./models";
import type { ModelsResponse } from "./types";

function modelsResponse(
  providers: Record<string, string[]>,
  inputPrices: Record<string, number | undefined> = {},
): ModelsResponse {
  const models = Object.fromEntries(
    Object.entries(providers).flatMap(([provider, providerModels]) =>
      providerModels.map((model): [string, ModelsResponse["models"][string]] => {
        const input = inputPrices[model];
        return [
          model,
          {
            provider,
            context_window: 128_000,
            ...(input === undefined
              ? {}
              : { pricing: { input, cache_read: input / 10, output: input * 2 } }),
          },
        ];
      }),
    ),
  );
  return { providers, models };
}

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

describe("groupedModels", () => {
  it("keeps declared Standard and Fast services adjacent using the Standard price", () => {
    const data = modelsResponse(
      { gpt: ["gpt-cheap-fast", "gpt-other", "gpt-cheap", "gpt-premium-fast", "gpt-premium"] },
      { "gpt-cheap": 1, "gpt-cheap-fast": 9, "gpt-other": 3, "gpt-premium": 5, "gpt-premium-fast": 10 },
    );
    data.models["gpt-cheap-fast"].fast_of = "gpt-cheap";
    data.models["gpt-premium-fast"].fast_of = "gpt-premium";
    expect(groupedModels(data)).toEqual([
      ["gpt", ["gpt-premium", "gpt-premium-fast", "gpt-other", "gpt-cheap", "gpt-cheap-fast"]],
    ]);
  });

  it("does not restore a hidden Standard or Fast member", () => {
    const data = modelsResponse(
      { mimo: ["mimo-standard", "mimo-ultraspeed", "mimo-other"] },
      { "mimo-standard": 1, "mimo-ultraspeed": 4, "mimo-other": 2 },
    );
    data.models["mimo-ultraspeed"].fast_of = "mimo-standard";
    expect(groupedModels(data, (model) => model !== "mimo-standard")).toEqual([
      ["mimo", ["mimo-ultraspeed", "mimo-other"]],
    ]);
    expect(groupedModels(data, (model) => model !== "mimo-ultraspeed")).toEqual([
      ["mimo", ["mimo-other", "mimo-standard"]],
    ]);
  });

  it("does not infer a family from a model suffix", () => {
    const data = modelsResponse(
      { gpt: ["gpt-standard", "gpt-other", "gpt-standard-fast"] },
      { "gpt-standard": 1, "gpt-other": 2, "gpt-standard-fast": 4 },
    );
    expect(groupedModels(data)).toEqual([
      ["gpt", ["gpt-standard-fast", "gpt-other", "gpt-standard"]],
    ]);
  });

  it("keeps API provider order while sorting each provider by input price descending", () => {
    const data = modelsResponse(
      {
        claude: ["claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-opus-5"],
        deepseek: ["deepseek-flash", "deepseek-v4-pro"],
      },
      {
        "claude-haiku-4-5-20251001": 0.2,
        "claude-sonnet-5": 2.0,
        "claude-opus-5": 5.0,
        "deepseek-flash": 0.1,
        "deepseek-v4-pro": 0.5,
      },
    );
    expect(groupedModels(data)).toEqual([
      ["claude", ["claude-opus-5", "claude-sonnet-5", "claude-haiku-4-5-20251001"]],
      ["deepseek", ["deepseek-v4-pro", "deepseek-flash"]],
    ]);
  });

  it("puts models with missing pricing after priced models", () => {
    const data = modelsResponse(
      { claude: ["claude-unpriced", "claude-haiku", "claude-sonnet"] },
      { "claude-haiku": 0.2, "claude-sonnet": 2.0 },
    );

    expect(groupedModels(data)).toEqual([
      ["claude", ["claude-sonnet", "claude-haiku", "claude-unpriced"]],
    ]);
  });

  it("preserves API order for models with equal prices", () => {
    const data = modelsResponse(
      { claude: ["claude-first", "claude-second", "claude-third"] },
      { "claude-first": 2.0, "claude-second": 2.0, "claude-third": 2.0 },
    );

    expect(groupedModels(data)).toEqual([
      ["claude", ["claude-first", "claude-second", "claude-third"]],
    ]);
  });

  it("returns an empty list when modelsData is undefined", () => {
    expect(groupedModels(undefined)).toEqual([]);
  });

  it("filters before sorting and drops providers left with no models", () => {
    const data = modelsResponse(
      {
        claude: ["claude-haiku-4-5-20251001", "claude-sonnet-5", "claude-opus-5"],
        deepseek: ["deepseek-v4-pro"],
      },
      {
        "claude-haiku-4-5-20251001": 0.2,
        "claude-opus-5": 5.0,
        "claude-sonnet-5": 2.0,
        "deepseek-v4-pro": 0.5,
      },
    );
    const result = groupedModels(data, (m) => m !== "claude-haiku-4-5-20251001" && m !== "deepseek-v4-pro");
    expect(result).toEqual([["claude", ["claude-opus-5", "claude-sonnet-5"]]]);
  });

  it("drops a provider entirely if every model is filtered out", () => {
    const data = modelsResponse({
      claude: ["claude-sonnet-5"],
      deepseek: ["deepseek-v4-pro"],
    });
    const result = groupedModels(data, (m) => m.startsWith("claude"));
    expect(result).toEqual([["claude", ["claude-sonnet-5"]]]);
  });
});

describe("isSuperseded", () => {
  const response: ModelsResponse = {
    providers: { deepseek: ["deepseek-v4-pro", "deepseek-flash"] },
    models: {
      "deepseek-v4-pro": {
        provider: "deepseek",
        context_window: 128_000,
        superseded_by: "deepseek-flash",
      },
      "deepseek-flash": {
        provider: "deepseek",
        context_window: 128_000,
        superseded_by: null,
      },
      "deepseek-v4-legacy": {
        provider: "deepseek",
        context_window: 128_000,
      },
    },
  };

  it("returns true when the registry supplies a replacement", () => {
    expect(isSuperseded(response, "deepseek-v4-pro")).toBe(true);
  });

  it("returns false for null or omitted replacements", () => {
    expect(isSuperseded(response, "deepseek-flash")).toBe(false);
    expect(isSuperseded(response, "deepseek-v4-legacy")).toBe(false);
  });

  it("returns false when the model metadata or catalog is absent", () => {
    expect(isSuperseded(response, "deepseek-v4-unknown")).toBe(false);
    expect(isSuperseded(undefined, "deepseek-v4-pro")).toBe(false);
  });
});
