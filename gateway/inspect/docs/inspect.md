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

`/inspect/live` adds a metadata-only `background_work` projection. Shell
summaries come from the same owning runner probe as the legacy `shells`
field. Schedules continue to come from the schedule owner and have their own
section. The projection is independent of timeline and foreground state.

`GET /api/agents/{agent_id}/inspect/background-tasks/{task_id}` resolves the
current placement and checks task membership. Shell details return a locator
for the existing shell capture route. A sub-agent owner may return one bounded
page, a continuation cursor, or a typed availability result. The owner
resolves cursors and records within the selected parent's scope. The Gateway
accepts opaque IDs and cursors and never uses them as filesystem paths.

The production Gateway reports CLI sub-agent observation as `unsupported`.
Native agents have no CLI sub-agents, and external harnesses currently have
no Inspector inventory provider. Session-retention signals do not expose a
public task inventory. The Inspector quietly omits an unsupported source and
still shows Meiva workers. An installed provider that times out reports
`offline`, which the Inspector displays alongside any other observed tasks.
The isolated fixture supplies owner responses through the same route contract.
Live metadata enumeration does not read child transcripts.

The live Inspector's `background_work.meiva_workers` lists direct hidden Meiva
children. It puts active workers first and then returns up to
`MEIVA_INSPECTOR_RECENT_IDLE_WORKERS_LIMIT` recent idling workers (20 by default)
so completed work cannot grow the live panel without bound. A hidden
worker is active while its turn runs, it owns a live PTY shell, or it owns an
active hidden worker. A visible child has its own sidebar entry.

The directory and live roster expose the three `active_*_count` fields on each
card. Both aggregate enabled schedules and active hidden children in the card
query. PTY counts are observed with one compact listing per registered runner,
independent of agent count and pagination. An unavailable runner contributes
zero observed shells, and databases without the visibility column treat every
agent as visible. The Inspector reads only worker metadata and PTY names.
