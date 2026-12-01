# Agent Inspect Router

`/api/agents/{id}/inspect/statistics` + `/inspect/live` + `/neighbors` — per-agent LLM cost/token usage + neighbor graph.

Statistics read LLM usage and price snapshots from the Postgres usage ledger.
The response carries API list-price USD, virtual subscription USD, calls without
a price and incomplete usage reports. Cache-hit rates divide reported cache
reads by input from reports that include cache metering. A window with nonzero
input and no cache metering returns a null cache-hit rate.

The statistics path serves only the explicit hour windows whitelisted by `StatsWindowHours`
(0/1/6/24/72/168/720) and cumulative-since-spawn; turn counts, exec outcomes, durations, TPS and
active time are not served (they came from persisted observations of `telemetry_events`, which
has no consumer and no writer left). The `/inspect/live` half remains
window-independent — see [Ops Surfaces (cluster admin + stats dashboard)](../../cluster/docs/ops-surfaces.md).

The Gateway lifespan owns shared SQL work until its native executor future
finishes, including after an HTTP waiter times out or disconnects. Identical
in-flight requests share one load, with at most four distinct-key leaders;
followers occupy no worker thread. Closing stops admission and drains these
physical calls before the pool closes. Each completed load retires its in-flight
claim and releases admission before notifying followers, including on failure;
a subsequent zero-TTL request therefore starts a fresh load. Loader errors still
reach active callers;
late failures go to the event loop's error reporting boundary with the query key,
without retries, replacement snapshots, or cancellation of unrelated service work.

Shell deadlines in `/inspect/live` and the shell monitor come only from
`agent_shell_ttls`. Row-less page and schedule sessions render no shell TTL;
their lifecycle is managed separately. Launch time never synthesizes a deadline.

## Background Tasks

`/inspect/live` returns shell summaries and active direct Meiva workers in
`background_work`. The owning runner supplies shell observations.
`shells_available` distinguishes an empty inventory from an unavailable runner.

`GET /api/agents/{agent_id}/inspect/background-tasks/{task_id}` resolves the
current placement and checks shell membership. A reachable, unexpired shell
returns a locator for the shell capture route.

Sub-Agents (`active_workers_count` and `meiva_workers`) count only hidden
(`NOT display_to_user`) child agents that are active: running a turn, owning an
observed shell, owning an enabled non-completed/non-cancelled schedule, or having
an active hidden descendant. Visible child agents already appear in the sidebar
tree, so they are excluded from their parent's count and recursive roll-up stops
at visible agents instead of penetrating them.

The Inspector lists enabled schedules owned by the agent, excluding completed
and cancelled schedules. The directory and live roster use the same predicate
for `active_schedules_count`, and declarative schedule settlement publishes
`AgentUpdated` whenever an owned one-shot `at` schedule finishes.

Roster, directory, and `/inspect/live` worker shell counts read per-machine Redis
snapshots (`meiva:shell_counts:<machine>` and `meiva:harness_background:<machine>`,
60s TTL) with bounded local `MGET` calls instead of fanning out synchronous
cross-machine `shell_counts` RPCs. Each runner keeps its PTY shell snapshot current
(`ShellActivitySync`) and publishes pending external harness background work
(`HarnessBackgroundSync` reading `bridge.background_work().pending_at(now)` on
resident runtimes, with immediate cleanup on session retirement/eviction/shutdown)
while emitting `AgentUpdated` on changes. Missing or expired keys for unreachable
or stopped runners contribute zero observed items without blocking reads.

External harness background items (`COMMAND`, `AGENT`, `SCHEDULE`/`CRON`/`WAKEUP`)
are merged read-only (`source="harness"`) into the same three Inspector sections
(`background_work.tasks`, `background_work.meiva_workers`, `schedules`) and the
same three sidebar activity counts (`active_shells_count`, `active_workers_count`,
`active_schedules_count`) without forging platform IDs or control routes.
