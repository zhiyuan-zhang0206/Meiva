const CONFIG_KEY_DISPLAY_NAMES: Record<string, string | undefined> = {
  machine: "Machine",
  harness: "Harness",
  llm_model: "Model",
  model: "Model",
  reasoning_effort: "Effort",
  effort: "Effort",
};

const HARNESS_DISPLAY_NAMES: Record<string, string | undefined> = {
  meiva: "Meiva",
  claude_code: "Claude Code",
  codex: "Codex",
  antigravity: "Antigravity",
  external_mcp: "External MCP",
  claude_duet: "Claude Duet",
};

const EFFORT_DISPLAY_NAMES: Record<string, string | undefined> = {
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

export function titleCaseIdentifier(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return "";
  return trimmed
    .split(/[_-]+/)
    .filter((word) => word.length > 0)
    .map((word) => word[0].toUpperCase() + word.slice(1).toLowerCase())
    .join(" ");
}

export function formatConfigKeyDisplayName(key: string): string {
  return CONFIG_KEY_DISPLAY_NAMES[key] ?? key;
}

export function formatHarnessDisplayName(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return "";
  return HARNESS_DISPLAY_NAMES[trimmed.toLowerCase()] ?? titleCaseIdentifier(trimmed);
}

export function formatEffortDisplayName(value: string): string {
  const trimmed = value.trim();
  if (!trimmed) return "";
  return EFFORT_DISPLAY_NAMES[trimmed.toLowerCase()] ?? titleCaseIdentifier(trimmed);
}
