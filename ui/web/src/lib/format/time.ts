// meiva:note
// This module is the single owner of turning an ISO instant into text a person reads; it replaced nine drifting implementations at the tz audit. Views see BROWSER-LOCAL time, a deliberate divergence from the host system zone an agent sees — consistency means one wording scheme per audience, not one clock for every audience. Each shape has one job: `formatAbsolute` (full precision with the weekday) for a dedicated "when exactly" slot and exact-time hover titles, `formatShort` (compact) for space-constrained rows, `formatRelative` (one signed compact wording, `in 4m` / `5m ago` / `just now`) for every compact relative-time surface, and `formatMessageTime` (long relative/calendar wording) for chat message stamps, which have room for `3 minutes ago` and a full date.
// meiva:link ui/web/src/lib/format/docs/time.md

// meiva:note
// Clock times are written in one of two formats, 24-hour by default: `15:45` or `3:45 PM`. The viewer has no 12/24-hour display setting today (`useTimeFormat` returns the 24-hour default), and `formatClockText` is the single owner of the choice for the viewer's local zone; every formatter here takes `clockFormat` so a future preference has one path and no call site can hard-code a 12-hour clock. Timezone names are never appended: the viewer's own zone is implied context.
// meiva:link ui/web/src/lib/format/docs/time.md

import {
  DEFAULT_CLOCK_FORMAT,
  normalizeDayPeriodSpace,
  type ClockFormat,
} from "./utils";

export {
  DEFAULT_CLOCK_FORMAT,
  normalizeDayPeriodSpace,
  type ClockFormat,
} from "./utils";

function pad2(value: number): string {
  return String(value).padStart(2, "0");
}

// meiva:note
// ClockTextOptions picks the clock reading and its precision: `seconds` appends `:SS`, and `milliseconds` appends `.mmm` (implying seconds).
// meiva:link ui/web/src/lib/format/docs/time.md
export interface ClockTextOptions {
  clockFormat?: ClockFormat;
  seconds?: boolean;
  milliseconds?: boolean;
}

// meiva:note
// formatClockText renders the viewer-local wall clock and is the one place the 12/24-hour choice is made: `15:45` in 24-hour or `3:45 PM` in 12-hour, with optional seconds and milliseconds.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatClockText(d: Date, opts: ClockTextOptions = {}): string {
  const { clockFormat = DEFAULT_CLOCK_FORMAT, seconds = false, milliseconds = false } = opts;
  const hour24 = d.getHours();
  const twelveHour = clockFormat === "12h";
  const hour = twelveHour ? (hour24 % 12 === 0 ? 12 : hour24 % 12) : hour24;
  let text = `${twelveHour ? hour : pad2(hour)}:${pad2(d.getMinutes())}`;
  if (seconds || milliseconds) text += `:${pad2(d.getSeconds())}`;
  if (milliseconds) text += `.${String(d.getMilliseconds()).padStart(3, "0")}`;
  if (twelveHour) text += hour24 < 12 ? " AM" : " PM";
  return text;
}

// meiva:note
// FormatAbsoluteOptions: `clockFormat` chooses 24- or 12-hour (default 24).
// meiva:link ui/web/src/lib/format/docs/time.md
export interface FormatAbsoluteOptions {
  clockFormat?: ClockFormat;
}

// meiva:note
// formatAbsolute renders the viewer-local full datetime with seconds and the abbreviated weekday: `2026-07-25 Sat 02:53:29`, and `2:53:29 AM` on the 12-hour clock. The weekday is always shown. An unparseable iso string yields an empty string; the caller substitutes its own placeholder.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatAbsolute(iso: string, opts: FormatAbsoluteOptions = {}): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const { clockFormat = DEFAULT_CLOCK_FORMAT } = opts;
  const parts = intlFormatter(undefined, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    weekday: "short",
  }).formatToParts(d);
  const get = (type: string) => parts.find((p) => p.type === type)?.value ?? "";
  const datePart = `${get("year")}-${get("month")}-${get("day")}`;
  const weekdayPart = ` ${get("weekday")}`;
  const timePart = formatClockText(d, { clockFormat, seconds: true });
  return `${datePart}${weekdayPart} ${timePart}`;
}

// meiva:note
// FormatShortOptions: `includeDate` prefixes `M/D` (default true; false gives a bare clock cell for a time today), and `clockFormat` chooses 24- or 12-hour (default 24).
// meiva:link ui/web/src/lib/format/docs/time.md
export interface FormatShortOptions {
  includeDate?: boolean;
  clockFormat?: ClockFormat;
}

// meiva:note
// formatShort renders the compact form `7/12 15:45` (`1:45 PM` on the 12-hour clock), or a bare wall-clock cell with `includeDate: false`, for space-constrained rows where the viewer's own clock is implied. An unparseable iso string yields an em dash.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatShort(iso: string, opts: FormatShortOptions = {}): string {
  const { includeDate = true, clockFormat = DEFAULT_CLOCK_FORMAT } = opts;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "—";
  const clock = formatClockText(d, { clockFormat });
  if (!includeDate) return clock;
  const mo = d.getMonth() + 1;
  const day = d.getDate();
  return `${mo}/${day} ${clock}`;
}

/** Compact elapsed span, floors: `45s` / `2h 14m` / `24d 3h` (the day tier
 *  kicks in past 24h). Used for runtimes and TTL-remaining countdowns. */
export function formatUptime(seconds: number): string {
  if (seconds < 60) return `${seconds}s`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m}m`;
  const h = Math.floor(m / 60);
  if (h < 24) return `${h}h ${m % 60}m`;
  const d = Math.floor(h / 24);
  const remH = h % 24;
  return remH ? `${d}d ${remH}h` : `${d}d`;
}

// meiva:note
// Signed compact relative time in both directions: `in 4m` (future), `5m ago` (past), and `just now` under a minute; seconds through years. This is the wording for compact rows (sidebar, hover cards, schedules), so a copy change there belongs here rather than at a call site. Chat message cards use `formatMessageTime` instead: a stamp has room for long wording (`3 minutes ago`) and calendar context, while compact rows do not. An unparseable iso string yields an em dash.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatRelative(
  iso: string,
  now: Date,
  { capitalize = false }: { capitalize?: boolean } = {},
): string {
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return "—";
  const deltaSec = Math.round((t - now.getTime()) / 1000);
  const mag = Math.abs(deltaSec);
  // meiva:note
  // `capitalize` is for a value that starts its own cell ("Just now, 10:17"),
  // not for one that continues a sentence ("Updated just now"). Pass it there.
  // meiva:link ui/web/src/lib/format/docs/time.md
  if (mag < 60) return capitalize ? "Just now" : "just now";
  const min = Math.floor(mag / 60);
  let span: string;
  if (min < 60) span = `${min}m`;
  else if (min < 60 * 24) span = `${Math.floor(min / 60)}h`;
  else if (min < 60 * 24 * 30) span = `${Math.floor(min / 60 / 24)}d`;
  else if (min < 60 * 24 * 365) span = `${Math.floor(min / 60 / 24 / 30)}mo`;
  else span = `${Math.floor(min / 60 / 24 / 365)}y`;
  return deltaSec > 0 ? `in ${span}` : `${span} ago`;
}

// meiva:note
// formatResetCountdown is the span inside a plugin quota card's "resets in …" line (the sidebar Status panel is the only surface). It keeps the unit that tells the viewer which day the reset lands on: under an hour `59m`, under a day `23h`, under two days `1d 23h` (`1d` on the exact day), and from two days on whole days `2d`. A bare `1d` used to hide whether 23 hours or nearly two days remained. Floors, never rounds up; the caller owns the "soon"/"awaiting refresh" wording for a span under a minute or already past. Deliberately separate from `formatRelative`, whose `in 1d` wording the other relative-time surfaces keep.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatResetCountdown(iso: string, now: Date): string {
  const t = new Date(iso).getTime();
  if (!Number.isFinite(t)) return "—";
  const min = Math.max(0, Math.floor((t - now.getTime()) / 60_000));
  if (min < 60) return `${min}m`;
  const hours = Math.floor(min / 60);
  if (hours < 24) return `${hours}h`;
  const days = Math.floor(hours / 24);
  if (days >= 2) return `${days}d`;
  const remHours = hours % 24;
  return remHours ? `${days}d ${remHours}h` : `${days}d`;
}

const MS_PER_DAY = 86_400_000;
const MS_PER_MINUTE = 60_000;
const MS_PER_HOUR = 60 * MS_PER_MINUTE;
const TOMORROW_DAYS = 1;
const WEEKDAY_DAYS_MAX = 6;
const DATE_DAYS_MIN = 30;

export interface FormatUpcomingOptions {
  timeZone?: string;
  clockFormat?: ClockFormat;
}

export interface FormatMessageTimeOptions {
  timeZone?: string;
  clockFormat?: ClockFormat;
}

// meiva:note
// formatUpcoming renders an upcoming instant as a clock time in the viewer's format (24-hour by default, 12-hour when `clockFormat` says so) plus the day context its viewer-local calendar date requires, and never as a bare clock time for a future day: clock only later today, 'Tomorrow' on the next local date, a weekday name from two to six days, a day count with the date from seven to 29 days, and the date alone from 30 days. The boundary is local midnight, not 24 elapsed hours, so a DST day still counts as one day. A past instant keeps the shared relative wording and an unparseable input yields an em dash.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatUpcoming(
  iso: string | Date,
  now: Date,
  opts: FormatUpcomingOptions = {},
): string {
  const target = new Date(iso);
  if (Number.isNaN(target.getTime())) return "—";
  if (target.getTime() <= now.getTime()) return formatRelative(target.toISOString(), now);

  const zone = opts.timeZone;
  const clockFormat = opts.clockFormat ?? DEFAULT_CLOCK_FORMAT;
  const targetDate = localDateFields(target, zone);
  const nowDate = localDateFields(now, zone);
  const days = dayOrdinal(targetDate) - dayOrdinal(nowDate);
  const clock = clockLabel(target, zone, clockFormat);
  const monthDay = monthDayLabel(target, zone, targetDate.year !== nowDate.year);

  if (days <= 0) return clock;
  if (days === TOMORROW_DAYS) return `Tomorrow ${clock}`;
  if (days <= WEEKDAY_DAYS_MAX) return `${weekdayLabel(target, zone)} ${clock}`;
  if (days < DATE_DAYS_MIN) return `In ${days} days (${monthDay})`;
  return monthDay;
}

// meiva:note
// formatMessageTime renders a chat message card's stamp: `Just now` under a minute (including a future instant under 60 seconds from clock skew), `N minute(s) ago` from one to 59 minutes, then the viewer-local calendar form `14:05` today, `Yesterday 14:05` on the previous local date, `2 days ago, Mon, Dec 15 14:05` two or more local dates back in the same year, and `1 year ago, Mon, Dec 15, 2025 14:05` in another year. The leading span of a dated stamp counts local calendar dates (see `calendarSpanAgo`). Relative wording wins under an hour even across midnight, and day boundaries use local calendar dates like formatUpcoming, so a DST day counts as one day. A future instant 60 seconds or more ahead takes the calendar form by its local date, with no leading span and never `in 3m`. An unparseable input yields an em dash.
// meiva:link ui/web/src/lib/format/docs/time.md
export function formatMessageTime(
  iso: string,
  now: Date,
  opts: FormatMessageTimeOptions = {},
): string {
  const target = new Date(iso);
  if (Number.isNaN(target.getTime())) return "—";
  const zone = opts.timeZone;
  const clockFormat = opts.clockFormat ?? DEFAULT_CLOCK_FORMAT;
  const elapsedMs = now.getTime() - target.getTime();
  if (Math.abs(elapsedMs) < MS_PER_MINUTE) return "Just now";
  if (elapsedMs >= MS_PER_MINUTE && elapsedMs < MS_PER_HOUR) {
    const minutes = Math.floor(elapsedMs / MS_PER_MINUTE);
    return `${countLabel(minutes, "minute")} ago`;
  }

  const targetDate = localDateFields(target, zone);
  const nowDate = localDateFields(now, zone);
  const days = dayOrdinal(nowDate) - dayOrdinal(targetDate);
  const clock = clockLabel(target, zone, clockFormat);
  if (days === 0) return clock;
  if (days === 1) return `Yesterday ${clock}`;
  const date = monthDayLabel(target, zone, targetDate.year !== nowDate.year);
  const stamp = `${weekdayLabel(target, zone)}, ${date} ${clock}`;
  // A future date (clock skew) has no "ago".
  return days > 0 ? `${calendarSpanAgo(targetDate, nowDate)}, ${stamp}` : stamp;
}

interface LocalDateFields {
  year: number;
  month: number;
  day: number;
}

// meiva:note
// Cache one `Intl.DateTimeFormat` per options/zone pair: constructing the ICU
// formatter is the expensive part of every render, so repeat renders and
// same-zone labels reuse one instance instead of rebuilding it.
// meiva:link ui/web/src/lib/format/docs/time.md
const intlFormatters = new Map<string, Intl.DateTimeFormat>();

function intlFormatter(
  timeZone: string | undefined,
  options: Intl.DateTimeFormatOptions,
): Intl.DateTimeFormat {
  const entries = Object.entries(options)
    .filter(([, value]) => value !== undefined)
    .sort(([left], [right]) => left.localeCompare(right));
  const key = `${timeZone ?? ""}\u0000${entries
    .map(([name, value]) => `${name}=${String(value)}`)
    .join("\u0000")}`;
  let formatter = intlFormatters.get(key);
  if (formatter === undefined) {
    formatter = new Intl.DateTimeFormat("en-US", { ...options, timeZone });
    intlFormatters.set(key, formatter);
  }
  return formatter;
}

function intlPart(
  d: Date,
  timeZone: string | undefined,
  options: Intl.DateTimeFormatOptions,
): string {
  return intlFormatter(timeZone, options).format(d);
}

function localDateFields(d: Date, timeZone?: string): LocalDateFields {
  const parts = intlFormatter(timeZone, {
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
  }).formatToParts(d);
  const num = (type: string) => Number(parts.find((p) => p.type === type)?.value);
  return { year: num("year"), month: num("month"), day: num("day") };
}

function dayOrdinal({ year, month, day }: LocalDateFields): number {
  return Math.round(Date.UTC(year, month - 1, day) / MS_PER_DAY);
}

function countLabel(count: number, unit: string): string {
  return `${count} ${unit}${count === 1 ? "" : "s"}`;
}

// meiva:note
// calendarSpanAgo words how far back a local date lies: days until one full calendar month has passed, then whole months, then years with the leftover months (omitted when zero). A month completes on the same day number, or on the last day of a month too short to have it, so Jan 31 is `1 month ago` on Feb 28.
// meiva:link ui/web/src/lib/format/docs/time.md
function calendarSpanAgo(from: LocalDateFields, to: LocalDateFields): string {
  const monthLength = new Date(Date.UTC(to.year, to.month, 0)).getUTCDate();
  const incomplete = to.day < Math.min(from.day, monthLength) ? 1 : 0;
  const months = (to.year - from.year) * 12 + (to.month - from.month) - incomplete;
  if (months === 0) return `${countLabel(dayOrdinal(to) - dayOrdinal(from), "day")} ago`;
  if (months < 12) return `${countLabel(months, "month")} ago`;
  const years = countLabel(Math.floor(months / 12), "year");
  const rest = months % 12;
  return rest ? `${years} ${countLabel(rest, "month")} ago` : `${years} ago`;
}

function clockLabel(d: Date, timeZone: string | undefined, clockFormat: ClockFormat): string {
  const twelveHour = clockFormat === "12h";
  return normalizeDayPeriodSpace(
    intlPart(d, timeZone, {
      hour: twelveHour ? "numeric" : "2-digit",
      minute: "2-digit",
      hour12: twelveHour,
    }),
  );
}

function weekdayLabel(d: Date, timeZone: string | undefined): string {
  return intlPart(d, timeZone, { weekday: "short" });
}

function monthDayLabel(d: Date, timeZone: string | undefined, withYear: boolean): string {
  return intlPart(d, timeZone, {
    month: "short",
    day: "numeric",
    ...(withYear ? { year: "numeric" } : {}),
  });
}
