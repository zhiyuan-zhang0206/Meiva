# Inspector reads and refresh

Two snapshot reads with independent loading and error state
(`lib/inspector/inspector-queries.ts`): current state (`inspectLiveQueryKey`),
and statistics for the selected time range (`inspectWindowedQueryKey`). Both keys carry the agent id,
run only while the panel is open and only for the selected agent, and abort their
HTTP request when the panel closes or the selection switches away (an observer
being disabled does not by itself cancel transport).

**Response identity.** Beyond the agent-scoped keys, each response is re-checked
against the selection before it can render: current state must echo
the selected agent, statistics must also echo the requested window
(`matchesInspectWindow`). A malformed or misrouted payload is never rendered —
not even as plain text under React Query's `keepPreviousData` — so one agent's
inspector can never appear under another selection. A new window's pending state
replaces the prior window's values with the section's loading `Spinner` instead of
showing the old numbers, rendering empty metric skeleton cards, or remounting the section.

**Refresh ownership.**

- Selection: opening and every agent switch are the query's mount trigger
  (`refetchOnMount: "always"`); a hot switch-back to a retained agent must and
  does refetch the two live reads (the panel is not remounted per switch, so an
  invalidate-on-transition owns this).
- Statistics refresh: the Cost + Activity section header's ⟳ re-fires the
  windowed statistics read alone.
- Task output: opening a shell preview starts its detail read. Its refresh
  control reads the selected shell output. Closing the row,
  closing the panel or switching agents aborts the read and discards its output.
- Window picker: re-scopes the windowed statistics read; `All` is cumulative
  since spawn (`null`), `5m` is `0`, and `1h` / `24h` / `7d` are the backend's
  supported subset. When the backend clamps the request to its retention, the
  option label shows the applied hours (`applied_window_hours`). The shared
  `WindowSelect` keeps a compact visible label separate from its transparent
  native select: touch devices retain a 16px native control to prevent iOS focus
  zoom without enlarging the section header's time range.
- Activity refresh: `agent_updated` invalidates the affected agent’s live query.
  Clicking a sidebar activity badge opens the Inspector, refreshes that query,
  and focuses the corresponding section once it is available.
- 60-second interval (while open) reconciles statistics; compact invalidation is
  commit-safe; a reconnect repairs the live read immediately
  (statistics reconcile on their next interval), and repeated reconnect storms
  never restart or refetch the expensive historical work.

Closing the panel aborts the browser's in-flight reads, but the gateway's
shared aggregate work keeps its own bounded admission and deadline — a cancelled
HTTP waiter does not shorten it.

**Failure rendering.** A failed refresh that still has data quietly keeps every section
without amber stale dots or questions (transient refresh failures remain silent while
TanStack Query retries in the background); a cold failure with no data replaces
the section body with an `InlineError` + retry (`Liveness` for the live read,
`Activity` for the windowed read). A retry re-fires only that section's read.

**Retention and the switch budget** (`lib/layout/switch-budget.ts`): inactive
queries retain responses per agent for `INSPECTOR_RETENTION_MS` (30 minutes).
A back-switch within that window renders the retained data immediately and
revalidates the two reads.

Parent: [Inspector Panel](inspector.md).
