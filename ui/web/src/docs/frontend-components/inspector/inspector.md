# Inspector Panel

`CurrentInspector` (`components/inspector/inspector-panel.tsx`) shows the single
selected agent from its live metadata. The Activity section has its own read
([reads and refresh](queries-and-refresh.md)). Each section's rendering facts are
in [section details](section-details/section-details.md), and Activity has its own
node ([Activity section](activity.md)).

**Section order.** Shells, Descendants, Schedules, Configuration, Context and
Activity. Descendants is a tree of rows
(`components/agents/descendant-tree.tsx`), shared with the composer dock. Its row
is the [sidebar](../agent-sidebar.md)'s (`AgentRow`); a harness's own sub-agent has
no conversation to open, so its row shows no hand cursor.

The Context section renders the selected Agent's latest `context_usage` from
the shared roster snapshot — used tokens and the model window — for all four
harnesses. It hides only when the snapshot carries no reading or the reading
has zero used tokens. External
harnesses supply the reading from their CLI session's `ContextUsage`, and the
Meiva harness from its latest checkpoint and configured model window.

**Empty and pending sections.** Shells, Descendants, Schedules and Context render
only when their data is present. While the Activity read is pending with no data,
`Section` (`components/inspector/inspector-section.tsx`) sets `aria-busy` and shows
a single `Spinner` without the header. Sidebar activity icons open the panel and
focus their corresponding section.

**Single column chrome owner.** `SharedContextPanel` owns the right column's
outer chrome at every breakpoint — the desktop `document-bar` with the
`ScanSearch` toggle, the mobile full-screen sheet with its `Back to messages` +
`ScanSearch` header, and the pinned bottom `question-region`
([shared user context](../../frontend-state/shared-context/shared-context.md)
and [Inspector mode](../../frontend-state/shared-context/inspector-mode/inspector-mode.md)).

Parent: [Frontend Components](../frontend-components.md).
