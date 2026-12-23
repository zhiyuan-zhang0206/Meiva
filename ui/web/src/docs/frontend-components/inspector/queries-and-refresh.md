# Inspector reads and refresh

The panel draws Shells, Descendants, Schedules, Configuration and Context from the
selected agent's live metadata. Only the Activity section makes its own read
(`CurrentCostActivitySection` in `components/inspector/inspector-cost-section.tsx`),
and only when the agent advertises it. The query key carries the agent id and the
selected window, and the query passes its abort signal to the read.

**Refresh.**

- The read refetches on every mount and when a turn of the open agent ends. It does not retry and
  does not refetch on window focus or reconnect.
- The section header's refresh button refetches it.
- Window picker: `All` is cumulative since spawn (`null`), `5m` is `0`, and
  `1h` / `24h` / `7d` are the rest. When the backend applies a shorter window than
  requested, the option label shows the applied hours (`applied_window_hours`).

**Failure rendering.** A failed refresh that still has data keeps the section
as it is. A failure with no data shows an `InlineError` with a retry button.

**Retention** (`lib/layout/switch-budget.ts`): the query keeps its data for
`INSPECTOR_RETENTION_MS` (30 minutes) after the panel stops reading it.

Parent: [Inspector Panel](inspector.md).
