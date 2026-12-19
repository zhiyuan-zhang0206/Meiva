import { describe, expect, it } from "vitest";

import {
  formatAbsolute,
  formatClockText,
  formatMessageTime,
  formatRelative,
  formatResetCountdown,
  formatShort,
  formatUpcoming,
  normalizeDayPeriodSpace,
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
  it("keeps a later-today instant as a bare clock time", () => {
    expect(upcoming("2026-10-17T17:30:00+08:00")).toBe("17:30");
  });

  it("labels tomorrow instead of showing a clock time alone (the reported case)", () => {
    expect(upcoming("2026-10-18T15:21:00+08:00")).toBe("Tomorrow 15:21");
  });

  it("calls 00:01 tomorrow when the local date changes, 20 minutes from now", () => {
    const now = new Date("2026-10-17T23:59:00+08:00");
    expect(upcoming("2026-10-18T00:01:00+08:00", now)).toBe("Tomorrow 00:01");
  });

  it("keeps today's clock for a target 23h59m away that stays on the same date", () => {
    const now = new Date("2026-10-18T00:00:00+08:00");
    expect(upcoming("2026-10-18T23:59:00+08:00", now)).toBe("23:59");
  });

  it("names the weekday two days out", () => {
    const now = new Date("2026-10-18T16:00:00+08:00");
    expect(upcoming("2026-10-20T15:21:00+08:00", now)).toBe("Tue 15:21");
  });

  it("still names the weekday at the tier's last day", () => {
    expect(upcoming("2026-10-23T09:05:00+08:00")).toBe("Fri 09:05");
  });

  it("switches to a dated countdown at exactly seven days", () => {
    expect(upcoming("2026-10-24T15:21:00+08:00")).toBe("In 7 days (Oct 24)");
  });

  it("keeps the countdown on the last day before the date tier", () => {
    expect(upcoming("2026-11-15T09:05:00+08:00")).toBe("In 29 days (Nov 15)");
  });

  it("renders a date at exactly one month (30 days)", () => {
    expect(upcoming("2026-11-16T15:21:00+08:00")).toBe("Nov 16");
  });

  it("appends the year when the target falls in another calendar year", () => {
    const now = new Date("2026-12-01T12:00:00+08:00");
    expect(upcoming("2027-01-05T09:00:00+08:00", now)).toBe("Jan 5, 2027");
  });

  it("counts a spring-forward day as one calendar day, not 24 hours", () => {
    const now = new Date("2026-03-07T20:00:00-05:00");
    expect(upcoming("2026-03-08T20:30:00-04:00", now, NEW_YORK)).toBe("Tomorrow 20:30");
  });

  it("counts a fall-back day as one calendar day, not 25 hours", () => {
    const now = new Date("2026-11-01T00:30:00-04:00");
    expect(upcoming("2026-11-02T00:10:00-05:00", now, NEW_YORK)).toBe("Tomorrow 00:10");
  });

  it("keeps today's clock across a 24.5-hour fall-back day", () => {
    const now = new Date("2026-11-01T00:30:00-04:00");
    expect(upcoming("2026-11-01T23:30:00-05:00", now, NEW_YORK)).toBe("23:30");
  });
});

describe("formatUpcoming clock format", () => {
  it("renders AM/PM times when the viewer picked 12-hour", () => {
    expect(upcoming("2026-10-17T17:30:00+08:00", NOW, SHANGHAI, "12h")).toBe("5:30 PM");
    expect(upcoming("2026-10-18T15:21:00+08:00", NOW, SHANGHAI, "12h")).toBe("Tomorrow 3:21 PM");
  });

  it("renders midnight and noon as 12 AM / 12 PM in 12-hour mode", () => {
    const midnight = new Date("2026-10-17T23:50:00+08:00");
    expect(upcoming("2026-10-18T00:05:00+08:00", midnight, SHANGHAI, "12h")).toBe("Tomorrow 12:05 AM");
    expect(upcoming("2026-10-18T12:05:00+08:00", midnight, SHANGHAI, "12h")).toBe("Tomorrow 12:05 PM");
  });
});

describe("formatUpcoming input handling", () => {
  it("keeps the existing relative wording for a past instant", () => {
    expect(upcoming("2026-10-17T16:21:00+08:00")).toBe("5m ago");
  });

  it("returns an em dash for an unparseable instant", () => {
    expect(upcoming("not-a-timestamp")).toBe("—");
  });

  it("defaults to the viewer's zone (the suite pins TZ=UTC)", () => {
    expect(formatUpcoming("2026-10-18T15:21:00Z", new Date("2026-10-17T16:26:00Z"))).toBe(
      "Tomorrow 15:21",
    );
  });

  it("judges the day boundary in the requested zone, not the process zone", () => {
    const now = new Date("2026-10-17T16:30:00Z");
    const target = "2026-10-18T00:15:00Z";
    expect(formatUpcoming(target, now, { timeZone: "UTC" })).toBe("Tomorrow 00:15");
    expect(formatUpcoming(target, now, { timeZone: SHANGHAI })).toBe("08:15");
  });
});

// meiva:note
// The suite pins TZ=UTC (tests/vitest.config.mts), so these timestamps render as UTC wall-clock values.
// meiva:link ui/web/src/lib/format/docs/time.md
const INSTANT = "2026-10-17T08:26:07.250Z";

describe("formatAbsolute clock format", () => {
  it("renders 24-hour text with the weekday and no zone name by default", () => {
    expect(formatAbsolute(INSTANT)).toBe("2026-10-17 Sat 08:26:07");
  });

  it("always includes the abbreviated weekday", () => {
    expect(formatAbsolute("2026-12-19T18:44:03Z")).toBe("2026-12-19 Sat 18:44:03");
  });

  it("renders a 12-hour clock when the viewer picked it", () => {
    expect(formatAbsolute(INSTANT, { clockFormat: "12h" })).toBe("2026-10-17 Sat 8:26:07 AM");
  });

  it("returns an empty string for an unparseable iso", () => {
    expect(formatAbsolute("not-a-timestamp")).toBe("");
  });
});

describe("formatMessageTime", () => {
  const NOW = new Date("2026-12-19T18:44:03Z");
  const ago = (ms: number) => new Date(NOW.getTime() - ms).toISOString();
  const ahead = (ms: number) => new Date(NOW.getTime() + ms).toISOString();
  const format = (
    iso: string,
    now: Date = NOW,
    opts: { timeZone?: string; clockFormat?: "24h" | "12h" } = {},
  ) => formatMessageTime(iso, now, { timeZone: "UTC", ...opts });

  it.each([
    ["59 s ago", ago(59_000), "Just now"],
    ["60 s ago", ago(60_000), "1 minute ago"],
    ["1 minute singular", ago(60_000), "1 minute ago"],
    ["3 minutes", ago(180_000), "3 minutes ago"],
    ["59 min 59 s ago", ago(59 * 60_000 + 59_000), "59 minutes ago"],
    ["60 min ago, same day", ago(60 * 60_000), "17:44"],
  ])("%s reads %s", (_label, iso, expected) => {
    expect(format(iso)).toBe(expected);
  });

  it("keeps the relative form under an hour across midnight", () => {
    expect(
      format("2026-12-19T23:58:00Z", new Date("2026-12-20T00:01:00Z")),
    ).toBe("3 minutes ago");
  });

  it("labels the previous local date as Yesterday", () => {
    expect(
      format("2026-12-19T23:00:00Z", new Date("2026-12-20T00:30:00Z")),
    ).toBe("Yesterday 23:00");
  });

  it("names the weekday and date from two local dates back", () => {
    expect(
      format("2026-12-15T14:05:00Z", new Date("2026-12-17T12:00:00Z")),
    ).toBe("Tue, Dec 15 14:05");
  });

  it("keeps the weekday and date form a week back", () => {
    expect(format("2026-12-12T14:05:00Z")).toBe("Sat, Dec 12 14:05");
  });

  it("says Yesterday without a year when Jan 1 sees Dec 31", () => {
    expect(
      format("2025-12-31T23:00:00Z", new Date("2026-01-01T00:30:00Z")),
    ).toBe("Yesterday 23:00");
  });

  it("shows the year when Jan 2 sees Dec 30 of the previous year", () => {
    expect(
      format("2025-12-30T14:05:00Z", new Date("2026-01-02T12:00:00Z")),
    ).toBe("Tue, Dec 30, 2025 14:05");
  });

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

  it("renders the calendar form on a 12-hour clock", () => {
    expect(format("2026-12-19T14:05:00Z", NOW, { clockFormat: "12h" })).toBe("2:05 PM");
    expect(
      format("2026-12-19T23:00:00Z", new Date("2026-12-20T00:30:00Z"), {
        clockFormat: "12h",
      }),
    ).toBe("Yesterday 11:00 PM");
  });

  it("shows Just now for a future instant under 60 seconds (clock skew)", () => {
    expect(format(ahead(30_000))).toBe("Just now");
  });

  it("uses the calendar form for a future instant 60 seconds or more ahead", () => {
    expect(
      format("2026-12-19T14:05:00Z", new Date("2026-12-19T14:03:00Z")),
    ).toBe("14:05");
    expect(format(ahead(120_000))).toBe("18:46");
  });

  it("returns an em dash for an unparseable instant", () => {
    expect(formatMessageTime("not-a-timestamp", NOW)).toBe("—");
  });
});

describe("formatShort clock format", () => {
  it("renders compact 24-hour text by default", () => {
    expect(formatShort(INSTANT)).toBe("10/17 08:26");
  });

  it("renders a bare clock cell with includeDate: false", () => {
    expect(formatShort(INSTANT, { includeDate: false })).toBe("08:26");
  });

  it("renders a 12-hour clock when the viewer picked it", () => {
    expect(formatShort(INSTANT, { clockFormat: "12h" })).toBe("10/17 8:26 AM");
    expect(formatShort(INSTANT, { clockFormat: "12h", includeDate: false })).toBe("8:26 AM");
  });
});

describe("formatClockText", () => {
  it("renders 24-hour hours zero-padded", () => {
    expect(formatClockText(new Date(INSTANT))).toBe("08:26");
    expect(formatClockText(new Date("2026-10-17T00:05:00Z"))).toBe("00:05");
  });

  it("renders 12-hour hours without a leading zero and with a day period", () => {
    expect(formatClockText(new Date(INSTANT), { clockFormat: "12h" })).toBe("8:26 AM");
    expect(formatClockText(new Date("2026-10-17T00:05:00Z"), { clockFormat: "12h" })).toBe("12:05 AM");
    expect(formatClockText(new Date("2026-10-17T12:05:00Z"), { clockFormat: "12h" })).toBe("12:05 PM");
  });

  it("appends seconds and milliseconds on request", () => {
    const d = new Date(INSTANT);
    expect(formatClockText(d, { seconds: true })).toBe("08:26:07");
    expect(formatClockText(d, { milliseconds: true })).toBe("08:26:07.250");
    expect(formatClockText(d, { clockFormat: "12h", seconds: true })).toBe("8:26:07 AM");
  });
});

describe("normalizeDayPeriodSpace", () => {
  it("turns ICU's narrow no-break space into a plain space", () => {
    expect(normalizeDayPeriodSpace("3:21\u202fPM")).toBe("3:21 PM");
  });

  it("turns a no-break space into a plain space", () => {
    expect(normalizeDayPeriodSpace("3:21\u00a0PM")).toBe("3:21 PM");
  });

  it("leaves an already-plain clock unchanged", () => {
    expect(normalizeDayPeriodSpace("3:21 PM")).toBe("3:21 PM");
  });
});

describe("formatRelative sub-minute bucket", () => {
  it("says 'just now' at zero seconds instead of a bare 'now'", () => {
    expect(formatRelative(NOW.toISOString(), NOW)).toBe("just now");
  });

  it("still says 'just now' at 59 seconds", () => {
    expect(formatRelative(new Date(NOW.getTime() - 59_000).toISOString(), NOW)).toBe("just now");
  });

  it("leaves the 60-second boundary on the minute tier", () => {
    expect(formatRelative(new Date(NOW.getTime() - 60_000).toISOString(), NOW)).toBe("1m ago");
  });

  it("capitalises 'Just now' only when the value starts its own cell", () => {
    expect(formatRelative(NOW.toISOString(), NOW, { capitalize: true })).toBe("Just now");
    expect(formatRelative(NOW.toISOString(), NOW)).toBe("just now");
    // meiva:note
    // Above a minute the wording already starts with a digit, so the flag is a
    // no-op.
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    expect(formatRelative(new Date(NOW.getTime() - 300_000).toISOString(), NOW, { capitalize: true })).toBe("5m ago");
  });

  it("says 'just now' for a future instant still under a minute", () => {
    expect(formatRelative(new Date(NOW.getTime() + 30_000).toISOString(), NOW)).toBe("just now");
  });
});

describe("formatResetCountdown", () => {
  const MIN = 60_000;
  const HOUR = 60 * MIN;
  const at = (ms: number) => new Date(NOW.getTime() + ms).toISOString();

  it.each([
    ["47h59m", 47 * HOUR + 59 * MIN, "1d 23h"],
    ["24h", 24 * HOUR, "1d"],
    ["23h", 23 * HOUR, "23h"],
    ["23h59m", 23 * HOUR + 59 * MIN, "23h"],
    ["1h", HOUR, "1h"],
    ["59m", 59 * MIN, "59m"],
    ["1m", MIN, "1m"],
    ["48h", 48 * HOUR, "2d"],
    ["2d23h", 71 * HOUR, "2d"],
    ["7d", 7 * 24 * HOUR, "7d"],
  ])("%s remaining reads %s", (_label, ms, expected) => {
    expect(formatResetCountdown(at(ms), NOW)).toBe(expected);
  });

  it("returns an em dash for an unparseable instant", () => {
    expect(formatResetCountdown("nope", NOW)).toBe("—");
  });
});
