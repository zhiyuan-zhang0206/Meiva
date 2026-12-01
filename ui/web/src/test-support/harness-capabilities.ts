import type { HarnessCapabilities } from "@/lib/contracts/types";
import type { Harness } from "@/lib/harness/harness";

const NATIVE_CAPABILITIES: HarnessCapabilities = {
  can_fork: true,
  can_compact: true,
  can_attach: true,
  can_restart_while_running: true,
  has_context_meter: true,
  has_run_timeline: true,
};

const FORKABLE_EXTERNAL_CAPABILITIES: HarnessCapabilities = {
  can_fork: true,
  can_compact: false,
  can_attach: false,
  can_restart_while_running: false,
  has_context_meter: false,
  has_run_timeline: false,
};

const ANTIGRAVITY_CAPABILITIES: HarnessCapabilities = {
  can_fork: false,
  can_compact: false,
  can_attach: false,
  can_restart_while_running: false,
  has_context_meter: false,
  has_run_timeline: false,
};

export function capabilitiesForHarness(harness: Harness = "meiva"): HarnessCapabilities {
  switch (harness) {
    case "meiva":
      return { ...NATIVE_CAPABILITIES };
    case "claude_code":
    case "codex":
      return { ...FORKABLE_EXTERNAL_CAPABILITIES };
    case "antigravity":
      return { ...ANTIGRAVITY_CAPABILITIES };
  }
}
