import { describe, expect, it } from "vitest";

import type { AgentUuid } from "../contracts/types";
import { attendedAgent, IDLE_AFTER_MS, isIdle } from "./focus-plan";

const AGENT = "0190a000-0000-7000-8000-000000000007" as AgentUuid;

describe("isIdle", () => {
  it("is idle after a quiet stretch or a blur", () => {
    expect(isIdle({ lastInputAt: 0, blurred: false }, IDLE_AFTER_MS - 1)).toBe(false);
    expect(isIdle({ lastInputAt: 0, blurred: false }, IDLE_AFTER_MS)).toBe(true);
    expect(isIdle({ lastInputAt: 0, blurred: true }, 1)).toBe(true);
  });
});

describe("attendedAgent", () => {
  it("names the agent on the page only while the reader is looking", () => {
    expect(attendedAgent({ agentOnPage: AGENT, visible: true, idle: false })).toBe(AGENT);
    expect(attendedAgent({ agentOnPage: AGENT, visible: false, idle: false })).toBeNull();
    expect(attendedAgent({ agentOnPage: AGENT, visible: true, idle: true })).toBeNull();
    expect(attendedAgent({ agentOnPage: null, visible: true, idle: false })).toBeNull();
  });
});
