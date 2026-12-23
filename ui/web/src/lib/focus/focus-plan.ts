// meiva:link meiva_meta_harness/domain/inbox/attention/README.md

import type { AgentUuid } from "../contracts/types";

export const IDLE_AFTER_MS = 5 * 60_000;

export const IDLE_CHECK_MS = 30_000;

export const INPUT_EVENTS = ["pointerdown", "pointermove", "keydown", "wheel", "touchstart"] as const;

export interface Presence {
  readonly lastInputAt: number;
  readonly blurred: boolean;
}

export function isIdle(presence: Presence, now: number): boolean {
  return presence.blurred || now - presence.lastInputAt >= IDLE_AFTER_MS;
}

export function attendedAgent(facts: {
  readonly agentOnPage: AgentUuid | null;
  readonly visible: boolean;
  readonly idle: boolean;
}): AgentUuid | null {
  return facts.visible && !facts.idle ? facts.agentOnPage : null;
}
