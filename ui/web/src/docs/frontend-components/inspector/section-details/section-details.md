# Inspector section details

Rendering facts of the panel's sections; the shell (layout, order, loading
contract) is in [Inspector Panel](../inspector.md)
and the reads behind them in
[reads and refresh](../queries-and-refresh.md).

**Open run timeline row.** The top entry is a link to `/insights/run/{agentId}`
that renders only when `harness === "meiva"` (external harnesses store no
LangGraph message checkpoints or understanding nodes, matching `ContextSection`).
When visible, it wears the same row chrome as the Page section's rows — the rounded
`bg-sidebar-accent/40` (`dark:bg-[#33322C]`) block with subtle border definition, a leading external-link icon that brightens on
hover, `11.5px` monospace values in anti-glare `#f0ede7` on dark surfaces, and the hover highlight — so the panel's clickable rows and `Metric` cells read as one
family. A cold failure gets the full error message (`InlineError`) in the body
instead. Background refresh failures stay silent while cached snapshots are retained.
**Activity** carries the cost, calls, tokens and cache-hit cells in its own node: [Activity section](../activity.md).

**Context** is the selected agent's context-window occupancy: a wide gauge
(`ContextMeter`, fixed at its comfortable `w-32` track width outside the
full-width Inspector slot, ticks at the soft and hard thresholds) with the
header badge showing occupancy as a percentage, then one row of two
side-by-side cells — used / window, and soft / hard limit in tokens (user ruling
2026-10-18: one row, not two stacked blocks). Clicking the gauge opens the
shared floating breakdown above it. It reads the timeline store's token slice,
the values `useTokenUsage` keeps for the selected agent, so the panel never
disagrees with the timeline about whose window it is showing. The section
renders nothing before the first LLM call (all zeros). Context occupancy lives
exclusively in the Inspector and on `/insights/run/{agentId}` — the composer
carries no context meter (user ruling 2026-11-01).

**Sub-Agents.** Active sub-agents from the Inspector snapshot link to their
conversations (read-only harness sub-agents render without a link and show the
same right-side activity badge when they hold active descendants). The sidebar
activity buttons and Inspector use the same icon metadata and order: Background
Shells, Sub-Agents, and Schedules.

**Background Shells.** Running sessions show their session ID and elapsed time.
Clicking a Meiva PTY shell row toggles an inline expandable live-tail pane right
under the row (only rows backed by a real Meiva PTY `shell_session_id` are
expandable; harness-internal background commands render read-only). An
unavailable shell observation shows an availability message alongside any known
sessions.

While expanded and the Inspector is visible, the inline tail polls
`GET /api/agents/{id}/shell/{sid}?lines=100` every 3s, renders scrollable
monospace output (`max-h-64`) that sticks to the bottom unless the reader has
scrolled up, and provides a manual refresh button alongside clean loading and
error states. Closing the row or panel, switching agents, or removing a finished
task unmounts its query and aborts in-flight reads.

**Schedules.** Renders the agent's associated schedules from the live snapshot —
both schedules owned by the agent (`owner_agent_id = agent_id`) and cluster-level
schedules created by it (`owner_agent_id IS NULL` with `created_by_agent_id = agent_id`),
ordered by status priority (`running`, `error`, `scheduled`, `stopped`, others) and
next launch time. The section hides itself when empty. Each platform schedule row opens the Settings modal directly to `Schedules` with that schedule expanded and highlighted (zero route jump), shows
the truncated name with full trigger/status/machine tooltip, a compact `Cluster`
badge whenever `owner_agent_id` is null, and either the next fire time (for
scheduled rows) or the localized status label on the right.

**Configuration.** Rows render every stored configuration entry's value — strings
pass through, everything else is JSON-stringified. The section is titled
`Configuration` (renamed from `Configuration overlay`, user 2026-11-08): what it
lists is the agent's configuration, and the word "overlay" named the storage
mechanism rather than the fact. `llm_model` is skipped: the
model is the agent's state, and it reads in Liveness instead (user 2026-10-21). Skill-list keys
(`skills_to_inject_into_system_prompt`, `skills_to_expand_at_start`) are stored
in the runtime's underscore Python projection and render in the canonical dash
spelling (the same rule as the `# Capabilities` index); `*` stays `*`.

**Liveness.** One merged section whose cells are birth, harness and model, the
harness, model, machine and status — the cell rules, including
what a pause or a queued wake renders, are in
[the Liveness section](liveness.md).

Open questions are rendered once in `SharedContextPanel`'s pinned bottom
`question-region` ([shared user context](../../../frontend-state/shared-context/shared-context.md)),
never duplicated inside the Inspector scroll body.

**No fabrication.** The panel renders the metrics, or nothing: coverage
verdicts, duration precision and retained-source notes are machinery that go to
the background log and alert episodes instead of the UI (user ruling 2026-09-17,
task #3869); unavailable metrics never become zero cost, zero throughput or a
verdict, and the fleet Alerts block is not part of the inspector (user ruling
2026-08-29). Formatting helpers are shared (`formatTokens`, `formatRelative` /
`formatAbsolute` / `formatShort` / `formatUpcoming` / `formatUptime`), so tests
assert against the shared helper's own output rather than re-deriving it. The
day-context table this section quotes is owned by
[Timestamp display](../../../../lib/format/docs/time.md).

Parent: [Inspector Panel](../inspector.md).
