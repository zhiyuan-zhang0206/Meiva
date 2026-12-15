// Shared helpers for the two GET /api/models consumers (spawn-button's
// picker + the Control > Display "Model picker" section) — both render the
// provider-grouped model list, one as a selectable dropdown, the other as
// per-model visibility toggles.

import type { components } from "./types-generated";
import type { ModelsResponse } from "./types";

// meiva:note
// The runtime loop an agent runs on: `meiva` is the built-in runtime, the others run the loop on an external CLI. The spawn form offers this choice at birth and a fork keeps its source's value. The frontend has no way to change it afterwards; a harness switch comes from the agent itself (`meiva.self.restart`) or from operators (restart API / CLI), and shares no conversation with the new harness. `launchable` is the platform's own answer to "can this machine actually start a session on it" - a harness can be installed (available) and still not launchable, and the UI says so rather than letting the choice look usable.
// meiva:link base/agents/docs/harness/harness.md

export type Harness = components["schemas"]["Harness"];

// meiva:note
// One machine's row: the probe's verdict plus what this build can start.
// meiva:link ui/web/src/docs/frontend-components/creation-availability/creation-availability.md
export type HarnessAvailability = components["schemas"]["HarnessAvailability"];

export type HarnessModelOption = components["schemas"]["HarnessModelOption"];

export type HarnessStatus = HarnessAvailability["status"];

export const HARNESSES: readonly Harness[] = [
  "meiva",
  "claude_code",
  "codex",
  "antigravity",
];

export const DEFAULT_HARNESS: Harness = "meiva";

// Display label for a provider key. `ModelsResponse.providers` is the
// source of truth for *which* providers/models exist and their order
// (gateway/agents/router.py:get_models, backed by
// base/lm/factory.py:SUPPORTED_MODELS) — this map only prettifies the
// label for providers we know about. An unrecognized provider (added
// server-side before this map catches up) still renders, just capitalized
// instead of using its conventional styling.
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
// meiva:link ui/web/src/docs/frontend-components/creation-availability/model-presentation.md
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

/**
 * Models grouped in API provider order, with each provider's models ordered
 * by Standard model input price descending, with declared Fast services
 * immediately after their visible Standard model. An optional
 * predicate filters individual models before sorting (e.g. the spawn picker
 * excludes user-hidden models); a provider left with no models after filtering
 * is dropped rather than rendered empty.
 */
export function groupedModels(
  modelsData: ModelsResponse | undefined,
  filter?: (model: string) => boolean,
): [provider: string, models: string[]][] {
  if (!modelsData) return [];
  const modelInfoByName: Record<
    string,
    ModelsResponse["models"][string] | undefined
  > = modelsData.models;
  return Object.entries(modelsData.providers)
    .map(([provider, models]): [string, string[]] => {
      const filteredModels = filter ? models.filter(filter) : [...models];
      const visibleModels = new Set(filteredModels);
      const families = new Map<string, string[]>();
      for (const model of filteredModels) {
        const standard = modelInfoByName[model]?.fast_of;
        const family = standard && visibleModels.has(standard) ? standard : model;
        const members = families.get(family) ?? [];
        members.push(model);
        families.set(family, members);
      }
      const comparePrice = (left: string, right: string) => {
        const leftPrice = modelInfoByName[left]?.pricing?.input;
        const rightPrice = modelInfoByName[right]?.pricing?.input;
        if (leftPrice === undefined) return rightPrice === undefined ? 0 : 1;
        if (rightPrice === undefined) return -1;
        return rightPrice - leftPrice;
      };
      const orderedModels = [...families.entries()]
        .sort(([left], [right]) => comparePrice(left, right))
        .flatMap(([family, members]) => {
          return [family, ...members.filter((m) => m !== family).sort(comparePrice)];
        });
      return [provider, orderedModels];
    })
    .filter(([, models]) => models.length > 0);
}

/**
 * Whether the registry superseded `model` — i.e. the spawn picker hides it by
 * default in favor of its replacement. Display-only: a superseded model stays
 * spawnable and config-valid; settings/config can still switch back to it.
 */
export function isSuperseded(modelsData: ModelsResponse | undefined, model: string): boolean {
  return Boolean(modelsData?.models[model]?.superseded_by);
}
