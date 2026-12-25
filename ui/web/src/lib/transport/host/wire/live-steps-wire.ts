import type { AgentStepsSnapshot } from "@/lib/contracts/types";

import { validateAgentStepsSnapshot } from "../wire-validators-generated.cjs";

export { validateAgentStepsSnapshot as isAgentStepsSnapshot };

export function parseAgentStepsSnapshot(value: unknown): AgentStepsSnapshot {
  if (!validateAgentStepsSnapshot(value)) throw new Error("Invalid agent steps snapshot.");
  return value;
}
