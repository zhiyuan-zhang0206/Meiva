import { describe, expect, it } from "vitest";

import {
  formatMessageTime,
  formatUpcoming,
} from "./time";

process.env.TZ = "UTC";

const SHANGHAI = "Asia/Shanghai";
const NEW_YORK = "America/New_York";

const NOW = new Date("2026-10-17T16:26:00+08:00");

function upcoming(
  iso: string,
  now: Date = NOW,
  timeZone = SHANGHAI,
  clockFormat?: "24h" | "12h",
): string {
  return formatUpcoming(iso, now, { timeZone, clockFormat });
}

describe("formatUpcoming day context (24-hour default)", () => {
  it("labels tomorrow instead of showing a clock time alone (the reported case)", () => {
    expect(upcoming("2026-10-18T15:21:00+08:00")).toBe("Tomorrow 15:21");
  });
});

describe("formatUpcoming input handling", () => {
  it("judges the day boundary in the requested zone, not the process zone", () => {
    const now = new Date("2026-10-17T16:30:00Z");
    const target = "2026-10-18T00:15:00Z";
    expect(formatUpcoming(target, now, { timeZone: "UTC" })).toBe("Tomorrow 00:15");
    expect(formatUpcoming(target, now, { timeZone: SHANGHAI })).toBe("08:15");
  });
});

describe("formatMessageTime", () => {
  const NOW = new Date("2026-12-19T18:44:03Z");
  const ahead = (ms: number) => new Date(NOW.getTime() + ms).toISOString();
  const format = (
    iso: string,
    now: Date = NOW,
    opts: { timeZone?: string; clockFormat?: "24h" | "12h" } = {},
  ) => formatMessageTime(iso, now, { timeZone: "UTC", ...opts });

  it("counts a DST transition day by local calendar dates, not elapsed hours", () => {
    expect(
      format("2026-11-01T00:10:00-04:00", new Date("2026-11-01T23:50:00-05:00"), {
        timeZone: NEW_YORK,
      }),
    ).toBe("00:10");
    expect(
      format("2026-03-07T12:00:00-05:00", new Date("2026-03-09T12:00:00-04:00"), {
        timeZone: NEW_YORK,
      }),
    ).toBe("Sat, Mar 7 12:00");
    expect(
      format("2026-03-07T20:00:00-05:00", new Date("2026-03-08T20:30:00-04:00"), {
        timeZone: NEW_YORK,
      }),
    ).toBe("Yesterday 20:00");
  });

  it("shows Just now for a future instant under 60 seconds (clock skew)", () => {
    expect(format(ahead(30_000))).toBe("Just now");
  });

  it("returns an em dash for an unparseable instant", () => {
    expect(formatMessageTime("not-a-timestamp", NOW)).toBe("—");
  });
});
