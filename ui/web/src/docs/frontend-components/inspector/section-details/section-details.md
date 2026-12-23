# Inspector section details

Rendering facts of the panel's sections; the shell (layout, order, loading
contract) is in [Inspector Panel](../inspector.md)
and the reads behind them in
[reads and refresh](../queries-and-refresh.md).

**Activity** carries the cost, calls, tokens and cache-hit cells in its own node: [Activity section](../activity.md). A cold failure gets the full error message (`InlineError`) in the body; background refresh failures stay silent while cached snapshots are retained. Current Chat omits the section entirely when the agent does not advertise `capabilities.activity` (for example external MCP agents with no host usage ledger).

**Context** is the selected Agent's context-window occupancy from the live
snapshot's `context_usage` (`used_tokens`, `window_tokens`) for every harness:
a wide gauge (`ContextMeter`, fixed at its comfortable `w-32` track width
outside the full-width Inspector slot) with the header badge showing occupancy
as a percentage, then one used / window cell. The section renders nothing
before a reading arrives or while used tokens are zero. Context occupancy lives
exclusively in the Inspector — the composer carries no context meter.

**Descendants.** Shows **active descendants only** — never
idle or off ones — keeping domain truth (`active_descendants` across all depths)
distinct from the sidebar's hidden-descendant badge projection (`active_hidden_descendants`);
see [canonical vocabulary](../../../../../../../docs/conventions/architecture/vocabulary.md#domain-truth-vs-ui-visibility-projection).
The selected conversation's active visible descendants follow the
[sidebar tree](../../agent-sidebar.md), including its hidden-agent setting and
nearest-visible-ancestor rule. The Inspector snapshot also supplies active
hidden descendants and harness-internal workers outside that branch, with `working`
entries first. Conversation rows share the sidebar hover card and open by UUID. Activity
buttons open the corresponding section for that agent. The hover card uses the snapshot's
start time when activity time is unavailable and its schedule count when schedule
details are unavailable. Observed harness sessions without a conversation UUID
render as compact single-line rows without inline session-scope subtitles or
relative timestamps, and show their full name, liveness, session scope, machine,
model, and relative `Active` time in the shared hover card.

**Shells.** One row per shell from the live metadata: label, `Shell` with the
session id or harness name, and elapsed time. The hover card shows the same
values. The section hides itself when there are no shells.

**Schedules.** The active schedules reported by the selected Agent's Host. Each
row shows the name, `Paused` or the trigger frequency, the next launch time when
known, and a tooltip with the trigger and machine. The section hides itself when
empty.

**Configuration.** Machine, Harness, Model and Effort from the live metadata.
Each displays an em dash when unavailable.

Open questions are rendered once in `SharedContextPanel`'s pinned bottom
`question-region` ([shared user context](../../../frontend-state/shared-context/shared-context.md)),
never duplicated inside the Inspector scroll body.

**No fabrication.** The panel renders the metrics, or nothing: coverage
verdicts, duration precision and retained-source notes are machinery that go to
the background log and alert episodes instead of the UI; unavailable metrics never become zero cost, zero throughput or a
verdict, and the fleet Alerts block is not part of the inspector. Formatting helpers are shared (`formatTokens`, `formatRelative` /
`formatAbsolute` / `formatShort` / `formatUpcoming` / `formatUptime`), so tests
assert against the shared helper's own output rather than re-deriving it. The
day-context table this section quotes is owned by
[Timestamp display](../../../../lib/format/docs/time.md).

Parent: [Inspector Panel](../inspector.md).
