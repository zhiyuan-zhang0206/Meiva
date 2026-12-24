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
    ).toBe("2 days ago, Sat, Mar 7 12:00");
    expect(
      format("2026-03-07T20:00:00-05:00", new Date("2026-03-08T20:30:00-04:00"), {
        timeZone: NEW_YORK,
      }),
    ).toBe("Yesterday 20:00");
  });

  it.each([
    ["2026-12-22", "2026-12-24", "2 days ago, Tue, Dec 22 23:00"],
    ["2026-11-25", "2026-12-24", "29 days ago, Wed, Nov 25 23:00"],
    ["2026-11-24", "2026-12-24", "1 month ago, Tue, Nov 24 23:00"],
    ["2026-01-31", "2026-02-27", "27 days ago, Sat, Jan 31 23:00"],
    ["2026-01-31", "2026-02-28", "1 month ago, Sat, Jan 31 23:00"],
    ["2026-01-31", "2026-03-01", "1 month ago, Sat, Jan 31 23:00"],
    ["2025-12-24", "2026-12-23", "11 months ago, Wed, Dec 24, 2025 23:00"],
    ["2025-12-24", "2026-12-24", "1 year ago, Wed, Dec 24, 2025 23:00"],
    ["2025-10-24", "2026-12-24", "1 year 2 months ago, Fri, Oct 24, 2025 23:00"],
    ["2024-12-24", "2026-12-24", "2 years ago, Tue, Dec 24, 2024 23:00"],
  ])("words how long ago %s was on %s by calendar date", (day, today, expected) => {
    expect(format(`${day}T23:00:00Z`, new Date(`${today}T01:00:00Z`))).toBe(expected);
  });

  it("shows Just now for a future instant under 60 seconds (clock skew)", () => {
    expect(format(ahead(30_000))).toBe("Just now");
  });

  it("returns an em dash for an unparseable instant", () => {
    expect(formatMessageTime("not-a-timestamp", NOW)).toBe("—");
  });
});
