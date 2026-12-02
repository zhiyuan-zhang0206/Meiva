// meiva:note
// Section anchor catalog for Settings (and config-group-defs). `id` is the
// element id / anchor target; `subs` are second-level anchors within a section.

import type { useTranslations } from "next-intl";

// meiva:note
// A section label's translation key, taken from the catalog next-intl already checks against
// the message file: a key that is renamed or removed fails the build instead of rendering its
// own name.
export type SectionLabelKey = Parameters<ReturnType<typeof useTranslations<"control.sections">>>[0];

// meiva:note
// Element id of the Settings modal's right-hand scroll container — deep-link
// anchor scrolling (`useSettledAnchorScroll`) targets this viewport.
export const CONTROL_SCROLL_ID = "control-scroll";

export interface ControlSubSection {
  id: string;
  label: string;
  labelKey?: SectionLabelKey;
}

export interface ControlSectionDef {
  id: string;
  label: string;
  labelKey?: SectionLabelKey;
  subs?: ControlSubSection[];
}

export const CONTROL_SECTIONS: ControlSectionDef[] = [
  { id: "guide", label: "Guide", labelKey: "guide" },
  {
    id: "config",
    label: "Config",
    labelKey: "config",
    subs: [
      { id: "config-per-model", label: "Per-model values", labelKey: "config-per-model" },
      { id: "config-llm", label: "LLM settings", labelKey: "config-llm" },
      { id: "config-prompts", label: "System prompts", labelKey: "config-prompts" },
      { id: "config-exec", label: "Agent execution", labelKey: "config-exec" },
      { id: "config-memory", label: "Agent memory & compact", labelKey: "config-memory" },
      { id: "config-sdk", label: "Agent SDK", labelKey: "config-sdk" },
      { id: "config-agent-infra", label: "Agent DB & infra", labelKey: "config-agent-infra" },
      { id: "config-daemon-events", label: "Daemon: events", labelKey: "config-daemon-events" },
      { id: "config-gateway", label: "Gateway", labelKey: "config-gateway" },
      { id: "config-connection", label: "Connection", labelKey: "config-connection" },
      { id: "config-dataplane", label: "Data plane", labelKey: "config-dataplane" },
      { id: "config-security", label: "Security & secrets", labelKey: "config-security" },
      { id: "config-general", label: "Display & general", labelKey: "config-general" },
      { id: "config-observability", label: "Observability", labelKey: "config-observability" },
      { id: "config-web", label: "Web", labelKey: "config-web" },
      { id: "config-services", label: "Services", labelKey: "config-services" },
      { id: "config-health", label: "Health probes", labelKey: "config-health" },
    ],
  },
  {
    id: "display",
    label: "Display",
    labelKey: "display",
    subs: [
      { id: "display-features", label: "Features", labelKey: "display-features" },
      { id: "display-timestamps", label: "Timestamps", labelKey: "display-timestamps" },
      { id: "display-timeline", label: "Timeline", labelKey: "display-timeline" },
      { id: "display-model-picker", label: "Model picker", labelKey: "display-model-picker" },
    ],
  },
  { id: "plugins", label: "Plugins", labelKey: "plugins" },
  { id: "mcp", label: "MCP", labelKey: "mcp" },
  { id: "skills", label: "Skills", labelKey: "skills" },
  { id: "schedules", label: "Schedules", labelKey: "schedules" },
];
