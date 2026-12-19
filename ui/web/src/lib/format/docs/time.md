# Timestamp display

`time.ts` is the single owner of turning an ISO instant into text a person
reads. Views see browser-local time — the viewer's zone, deliberately unlike the
cluster timezone an agent sees. Each shape has one job: `formatAbsolute` (full
precision in local time with the abbreviated weekday, without appending a
timezone name), `formatShort` (compact rows), `formatRelative` (compact signed
wording, `in 4m` / `5m ago` / `just now`), `formatMessageTime` (long relative or
calendar wording for chat message stamps) and `formatUpcoming` (an upcoming
instant with its day context). `formatResetCountdown` is the one exception to
`formatRelative`: the quota "resets in …" span in the sidebar Status panel, which
keeps the hours below two days (`59m` / `23h` / `1d 23h`, then `2d`) so a bare
`1d` cannot hide 23 versus 47 hours (user 2026-11-21).

`formatRelative`'s compact wording stays on the compact surfaces — the sidebar,
agent hover cards and schedules. A chat message stamp has room for fuller wording
and needs day context, so it uses `formatMessageTime` instead: `3 minutes ago`
reads naturally in a message footer, while `3m ago` alone would be a second
notation for the same stamp, and compact rows have no room for `Yesterday 14:05`
or `Mon, Dec 15 14:05`.

`formatAbsolute` always includes the abbreviated weekday (`2026-12-19 Sat
18:44:03`); the old weekday option and its setting are gone.

## Clock format and date format

Two `display.*` user settings drive every clock render. Their defaults are what
a viewer who never opened Display settings sees.

| Setting               | Values          | Default | Effect                                                              |
| --------------------- | --------------- | ------- | ------------------------------------------------------------------- |
| `display.clock_format` | `24h` \| `12h` | `24h`   | `15:45` vs `3:45 PM` on every clock surface                          |
| `display.date_format`  | `absolute` \| `relative` | `absolute` | `formatFuture` on a future instant: `Tomorrow 15:21` vs `in 22h` |

`formatFuture` is the one place that absolute/relative choice is made: it renders
`formatUpcoming` under `absolute` and `formatRelative` (`in 22h`, `in 12m`) under
`relative`, so no surface composes both and none prints a second, smaller line
under the value it already shows. Absolute is the default because a bare span
cannot say which day it lands on (user 2026-10-29, on the Inspector's paused
heartbeat, which then carried a relative span as its sub line).

`formatClockText` owns the 12/24-hour choice for the viewer's local zone;
`formatShort` composes it. `formatUpcoming`
renders through `Intl` because it accepts an explicit zone, and takes the same
`clockFormat`; `formatMessageTime` uses the same calendar helpers and clock
choice. Components read the clock format through `useTimeFormat` — a literal
`hour12` at a call site is a bug. A missing key means the default, not an error:
`user_settings` stores only what the viewer changed, so an old row renders
24-hour. Timezone names (`GMT+8`, `PDT`, `UTC`) are never appended to timestamps
(user ruling 2026-11-01).

## Message stamps

Chat message cards stamp their footer through `ItemTimestamp`. The visible text
is viewer-local and follows `display.clock_format` (24-hour default, `2:05 PM`
on 12-hour); day boundaries are local midnights and use calendar-date arithmetic,
so a DST day counts as one day:

| When (relative to now) | Text |
| --- | --- |
| under 60 s ago (also any future instant under 60 s: clock skew) | `Just now` |
| 1–59 minutes ago | `1 minute ago`, `3 minutes ago` (full word, singular at 1) |
| 60 minutes or more ago, same local date | `14:05` |
| previous local date | `Yesterday 14:05` |
| two or more local dates back, same year | `Mon, Dec 15 14:05` |
| a different year | `Mon, Dec 15, 2025 14:05` |
| a future instant 60 s or more ahead (skew) | the calendar form by its local date (same day: `14:05`), never `in 3m` |

Under one hour the relative form wins even across midnight (23:58 seen at 00:01
is `3 minutes ago`). The visible stamp lost precision, so it renders a `<time
dateTime={iso} title={absolute}>` whose `title` is `formatAbsolute`
(`2026-12-19 Sat 18:44:03`): the exact time is now one hover away. Relative
labels and the midnight rollover update from the one shared page clock
(`useNow` over `useWallNow`), so all cards re-render from one interval rather
than each owning a timer.

## Why day context

A clock reading alone cannot say which day it means. The Inspector's "Next
heartbeat" showed `3:21 PM` while the clock read 4:26 PM: the value was
tomorrow's, but it read as a time that had already passed (user report
2026-10-17). `formatUpcoming` therefore renders an upcoming instant as a clock
time plus the minimum day context, and never as a bare clock for a future day:

| Calendar days from now | Rendering                       | Example                |
| ---------------------- | ------------------------------- | ---------------------- |
| later today            | clock                           | `15:21`                |
| tomorrow               | `Tomorrow` + clock              | `Tomorrow 15:21`       |
| 2–6                    | weekday + clock                 | `Tue 15:21`            |
| 7–29                   | day count + date                | `In 7 days (Oct 24)`   |
| 30 and beyond          | date, year only when it differs | `Nov 5`, `Jan 5, 2027` |
| already past           | the shared relative wording     | `5m ago`               |

Examples use the default 24-hour clock; the 12-hour setting renders the same
rows as `3:21 PM`, `Tomorrow 3:21 PM`, `Tue 3:21 PM`.

**Boundaries.** The day changes at the viewer's local midnight, not after 24
elapsed hours: a target 20 minutes away at 00:01 is "Tomorrow". The day count is
calendar arithmetic over the local date fields, so a DST day (23 or 25 hours)
still counts as exactly one day. Seven days is the first day of the day-count
tier; 30 days is the first day of the date tier, because beyond roughly a month
a day count is harder to place than the date itself. The weekday tier stops at
six days — a seventh day repeats the weekday name, so the name would stop
distinguishing anything.

**Rendering details.** A date carries its year only when it falls in another
calendar year, so a target twelve months out cannot repeat the same ambiguity.
The clock is `formatClockText` output: `15:21` in the default 24-hour format,
`3:21 PM` when the viewer picks 12-hour. The 12-hour form replaces ICU's narrow
no-break space before the day period with a plain space, so the string is
identical across Node/ICU versions and copies cleanly. That normalization is its
own helper (`normalizeDayPeriodSpace`) tested directly: today's ICU already
emits a plain space, so asserting it through a rendered clock would pass with the
normalization deleted.

Consumers: timeline card stamps (`formatMessageTime`, with `formatItemTime` /
`formatAbsolute` as the exact hover title), the Inspector's birth cell, question
details, sidebar absolute times, and alert hover titles. The Inspector's
Liveness cells are the first `formatUpcoming` consumer; see
[Inspector section details](../../../docs/frontend-components/inspector/section-details/section-details.md).
