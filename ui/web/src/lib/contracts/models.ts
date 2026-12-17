// Display labels for the harness, model and reasoning effort an agent runs on.

import type { components } from "./types-generated";

// meiva:note
// The runtime loop an agent runs on: `meiva` is the built-in runtime, the others run the loop on an external CLI. The spawn form offers this choice at birth and a fork keeps its source's value. The frontend has no way to change it afterwards; a harness switch comes from the agent itself (`meiva.self.restart`) or from operators (restart API / CLI), and shares no conversation with the new harness. `launchable` is the platform's own answer to "can this machine actually start a session on it" - a harness can be installed (available) and still not launchable, and the UI says so rather than letting the choice look usable.
// meiva:link base/agents/docs/harness/harness.md

export type Harness = components["schemas"]["Harness"];

export const HARNESSES: readonly Harness[] = [
  "meiva",
  "claude_code",
  "codex",
  "antigravity",
];

// Display label for a provider key: this map only prettifies the label for
// providers we know about. An unrecognized provider still renders, just
// capitalized instead of using its conventional styling.
const PROVIDER_LABELS: Record<string, string> = {
  deepseek: "DeepSeek",
  claude: "Claude",
  gemini: "Gemini",
  gpt: "GPT",
  grok: "Grok",
  mimo: "MiMo",
  kimi: "Kimi",
  glm: "GLM",
  qwen: "Qwen",
};

export function providerLabel(provider: string): string {
  return (
    PROVIDER_LABELS[provider] ??
    (provider.length > 0 ? provider[0].toUpperCase() + provider.slice(1) : provider)
  );
}

export function normalizeModelId(model: string): string {
  const trimmed = model.trim();
  return trimmed.toLowerCase().endsWith("[1m]") ? trimmed.slice(0, -4) : trimmed;
}

// meiva:note
// Labels are presentation only. A label names the canonical model ID (`normalizeModelId`, the
// backend's `normalize_model_id` rule: Claude Code's trailing `[1m]` context-window selector is not
// part of a model's name), version separators become decimals, vendor spellings retain their
// branding, and every selection still sends its exact ID.
// meiva:link ui/web/src/docs/frontend-components/model-presentation.md
export function modelLabel(model: string): string {
  const parts = normalizeModelId(model).replace(/(\d)-(\d)(?=-|$)/g, "$1.$2").split("-");
  const [provider, ...words] = parts;
  return [providerLabel(provider), ...words.map((word) => {
    if (/^(?:oss|fp\d+|\d+b|v\d+(?:\.\d+)*)$/i.test(word)) return word.toUpperCase();
    return word.length > 0 ? word[0].toUpperCase() + word.slice(1) : word;
  })].join(" ");
}

const EFFORT_LABELS: Record<string, string | undefined> = {
  none: "None",
  minimal: "Minimal",
  low: "Low",
  medium: "Medium",
  high: "High",
  xhigh: "Extra High",
  extra_high: "Extra High",
  max: "Max",
  ultra: "Ultra",
};

export function reasoningEffortLabel(effort: string): string {
  const trimmed = effort.trim();
  if (!trimmed) return "";
  const known = EFFORT_LABELS[trimmed.toLowerCase()];
  if (known !== undefined) return known;
  return trimmed
    .split(/[_-]+/)
    .filter((word) => word.length > 0)
    .map((word) => word[0].toUpperCase() + word.slice(1).toLowerCase())
    .join(" ");
}
