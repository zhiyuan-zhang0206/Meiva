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

**Configuration.** Machine, Harness, Model and Effort from the live metadata.
Each displays an em dash when unavailable.

Open questions are rendered once in `SharedContextPanel`'s pinned bottom
`question-region` ([shared user context](../../../frontend-state/shared-context/shared-context.md)),
never duplicated inside the Inspector scroll body.

**No fabrication.** The panel renders the metrics, or nothing: coverage
verdicts, duration precision and retained-source notes are machinery that go to
the background log and alert episodes instead of the UI; unavailable metrics never become zero cost, zero throughput or a
verdict, and the fleet Alerts block is not part of the inspector. Formatting helpers are shared (`formatTokens`, `formatRelative` /
`formatAbsolute` / `formatUpcoming` / `formatUptime`), so tests
assert against the shared helper's own output rather than re-deriving it. The
day-context table this section quotes is owned by
[Timestamp display](../../../../lib/format/docs/time.md).

Parent: [Inspector Panel](../inspector.md).
