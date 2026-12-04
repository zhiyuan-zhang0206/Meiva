import { describe, expect, it } from "vitest";

import { attendedAgent, IDLE_AFTER_MS, isIdle } from "./focus-plan";

describe("isIdle", () => {
  it("is idle after a quiet stretch or a blur", () => {
    expect(isIdle({ lastInputAt: 0, blurred: false }, IDLE_AFTER_MS - 1)).toBe(false);
    expect(isIdle({ lastInputAt: 0, blurred: false }, IDLE_AFTER_MS)).toBe(true);
    expect(isIdle({ lastInputAt: 0, blurred: true }, 1)).toBe(true);
  });
});

describe("attendedAgent", () => {
  it("names the agent on the page only while the reader is looking", () => {
    expect(attendedAgent({ agentOnPage: 7, visible: true, idle: false })).toBe(7);
    expect(attendedAgent({ agentOnPage: 7, visible: false, idle: false })).toBeNull();
    expect(attendedAgent({ agentOnPage: 7, visible: true, idle: true })).toBeNull();
    expect(attendedAgent({ agentOnPage: null, visible: true, idle: false })).toBeNull();
  });
});
