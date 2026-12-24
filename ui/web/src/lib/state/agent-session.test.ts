import { describe, expect, it } from "vitest";

import { fakeBrowser } from "@/lib/browser/testing";

import { AGENT_RECORDS_MAX, AGENT_RECORD_TTL_MS, agentRecords, type AgentRecord } from "./agent-session";

interface Note extends AgentRecord {
  readonly text: string;
}

const KEY = "test.notes";
const notes = agentRecords<Note>(KEY, ({ text, savedAt }) => (
  typeof text === "string" && typeof savedAt === "number" ? { text, savedAt } : null
));
const NOW = 1_800_000_000_000;

describe("agentRecords", () => {
  it("keeps one record per Agent across a reload, and removes only the one named", () => {
    const browser = fakeBrowser({ session: {} });
    notes.save(browser.session, "a", { text: "A", savedAt: NOW });
    notes.save(browser.session, "b", { text: "B", savedAt: NOW });
    notes.remove(browser.session, "a", NOW);
    const reloaded = fakeBrowser({ session: { [KEY]: browser.sessionValues.get(KEY)! } });
    expect(notes.read(reloaded.session, "a", NOW)).toBeNull();
    expect(notes.read(reloaded.session, "b", NOW)).toEqual({ text: "B", savedAt: NOW });
    notes.remove(browser.session, "b", NOW);
    expect(browser.sessionValues.has(KEY)).toBe(false);
  });

  it("drops the Agents saved longest ago beyond the cap, and records past their age", () => {
    const { session } = fakeBrowser({ session: {} });
    for (let i = 0; i < AGENT_RECORDS_MAX + 1; i++) notes.save(session, `agent-${i}`, { text: "x", savedAt: NOW + i });
    expect(notes.read(session, "agent-0", NOW)).toBeNull();
    expect(notes.read(session, "agent-1", NOW)).not.toBeNull();
    expect(notes.read(session, `agent-${AGENT_RECORDS_MAX}`, NOW)).not.toBeNull();
    expect(notes.read(session, "agent-1", NOW + AGENT_RECORD_TTL_MS + 2)).toBeNull();
  });

  it("refreshes the age of an unchanged record at most once a minute", () => {
    const { session } = fakeBrowser({ session: {} });
    notes.save(session, "a", { text: "A", savedAt: NOW });
    notes.save(session, "a", { text: "A", savedAt: NOW + 59_999 });
    expect(notes.read(session, "a", NOW)?.savedAt).toBe(NOW);
    notes.save(session, "a", { text: "A", savedAt: NOW + 60_000 });
    expect(notes.read(session, "a", NOW)?.savedAt).toBe(NOW + 60_000);
  });

  it("reads broken or foreign stored values as nothing kept", () => {
    const { session } = fakeBrowser({ session: {} });
    for (const broken of ["{broken", "null", "[1]", JSON.stringify({ a: { text: 1 } })]) {
      session.write(KEY, broken);
      expect(notes.read(session, "a", NOW)).toBeNull();
    }
  });

  it("keeps records in memory for this page when the browser refuses storage", () => {
    const browser = fakeBrowser({ session: {} });
    browser.refuseStorage(true);
    notes.save(browser.session, "a", { text: "A", savedAt: NOW });
    expect(notes.read(browser.session, "a", NOW)?.text).toBe("A");
    expect(notes.read(fakeBrowser({ session: {} }).session, "a", NOW)).toBeNull();
    notes.remove(browser.session, "a", NOW);
    expect(notes.read(browser.session, "a", NOW)).toBeNull();
  });
});
