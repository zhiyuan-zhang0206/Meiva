import { expect, it } from "vitest";

import { agentLivenessState, isAgentActive, withRunState } from "./liveness";

it("retains independent background activity when a foreground turn ends", () => {
  const idle = { status: "idle", activeTurnId: null } as const;
  const row = { status: "running", working: true, liveness: "working", active: true, active_shells_count: 0 } as const;
  expect(withRunState({ ...row, has_live_background: true }, idle)).toMatchObject({
    working: false, active: true, liveness: "active", status: "idling", active_shells_count: 0,
  });
  expect(withRunState(row, idle)).toMatchObject({ active: false, liveness: "idle" });
  const waiting = { status: "idling", has_live_background: true } as const;
  expect(isAgentActive(waiting)).toBe(true);
  expect(agentLivenessState(waiting)).toBe("active");
  expect(agentLivenessState({ ...waiting, liveness: "unavailable" })).toBe("unavailable");
});
