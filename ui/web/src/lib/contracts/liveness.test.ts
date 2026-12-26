import { expect, it } from "vitest";

import { agentLivenessState, isAgentActive, withRunState } from "./liveness";

it("retains descendant, shell, and server-derived activity when a foreground turn ends", () => {
  const idle = { status: "idle", activeTurnId: null } as const;
  const row = { status: "running", working: true, liveness: "working", active: true, active_shells_count: 0 } as const;
  expect(withRunState({ ...row, active_descendants_count: 1 }, idle)).toMatchObject({
    working: false, active: true, liveness: "active", status: "idling", active_shells_count: 0,
  });
  expect(withRunState({ ...row, active_shells_count: 1 }, idle)).toMatchObject({ active: true, liveness: "active" });
  expect(withRunState(row, idle)).toMatchObject({ active: false, liveness: "idle" });
  const waiting = { status: "idling", active: true } as const;
  expect(isAgentActive(waiting)).toBe(true);
  expect(agentLivenessState(waiting)).toBe("active");
  expect(agentLivenessState({ ...waiting, liveness: "unavailable" })).toBe("unavailable");
});
