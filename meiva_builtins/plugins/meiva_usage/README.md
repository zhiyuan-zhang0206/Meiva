# meiva_usage — Scheduled Multi-Account Usage and Balance Collectors

## What is it

`meiva_usage` is a built-in plugin that periodically queries account balances, credit limits,
and usage metrics from LLM providers (`claude`, `codex`, `antigravity`, `deepseek`, `openai`, `anthropic`) across
multiple accounts and target machines, and publishes current readings into `plugin_stats`.

Each collector is declared in the cluster-pinned configuration (`configs/meiva_usage/config.json`)
via `CollectorConfig`. Through declarative contribution faces, the plugin provisions both:
1. **Dynamic status cards** (`ui.statsFace` -> `ui_stats.py`): displayed in the Meiva UI dashboard.
2. **Declarative background schedules** (`schedules.face` -> `schedules.py`): reconciled into the
   cluster database and launched on target machines by the `ScheduleManager`.

## Architecture & Components

### 1. Multi-account collector configuration (`default_config.py`)

`UsageConfig` carries a tuple of `CollectorConfig` items scoped as `cluster-pinned`:
- `provider`: One of `claude`, `codex`, `antigravity`, `deepseek`, `openai`, `anthropic`.
- `machine`: Target cluster machine where the probe runs (e.g. `gateway`, `company-air`).
- `interval_minutes`: Polling cadence in minutes. The default and minimum for `claude` and
  `antigravity` are 15 minutes because each poll starts an interactive CLI and opens its quota panel.
- `key_env`: Environment variable name supplying the provider API key (e.g. `DEEPSEEK_API_KEY`, `OPENAI_ADMIN_KEY`, `ANTHROPIC_ADMIN_KEY`).
- `credentials_path`: Codex home directory override.
- `account_email`: Account identifier (for Codex RPC multi-account selectors).
- `known_balance_usd`: Optional prepaid dollar baseline for `openai` and `anthropic` cost collectors.
- `balance_as_of`: Optional UTC ISO date (`YYYY-MM-DD`) anchoring the prepaid baseline; spend on or after this date is subtracted from `known_balance_usd`.

### 2. Declarative faces

- **UI stats face (`ui_stats.py`)**:
  Contributes `tuple[StatCardSpec, ...]` for all collectors with `enabled=True`. Evaluated
  dynamically against the current `UsageConfig`, generating status cards rendered by the gateway
  in `/api/ui/contributions`. Each enabled collector contributes one card with its own ID.
  An Antigravity collector contributes two cards using the existing `<id>-gemini` and
  `<id>-claude-gpt` IDs.

- **Schedules face (`schedules.py`)**:
  Contributes `tuple[ScheduleSpec, ...]` for active collectors (`enabled=True`). Each schedule
  is a declarative `every` trigger using `interval_minutes * 60`, and embeds a canonical
  `# collector_spec: {...}` JSON comment in its script. When an operator modifies collector
  intervals or parameters, reconciliation updates the same row in place while preserving its
  enabled state.

### 3. Schedule runner & probe execution (`runner.py`)

The schedule script executes `run_from_schedule(MEIVA_SCHEDULE_INPUTS, collector_id=...)`:
- **Single round**: One no-PTY process performs at most one provider probe and exits. The
  schedule manager owns cadence, timeout, run history, and single-flight admission.
- **Config resolution**: Resolves configuration through `read_plugin_config`, supporting local
  gateway checkouts as well as split agent-runners that receive `MEIVA_PLUGIN_CLUSTER_CONFIG`
  via `GET /api/bootstrap`.
- **Machine attribution**: Passes the current machine identity to `refresh_collector_once`.
- **Card store (`card_store.py`)**: The cycle reads a card's cached reading and writes the card it
  settled on through a `CardStore`; the schedule entry hands it `PluginStatsCards`, the
  `plugin_stats` rows of the database it lent. The tests hand it an in-memory store, so the
  hysteresis and rate-limit decisions run without a database.
- **Telemetry binding**: Binds the runner's event pipeline for the round
  (`init_gateway_process`, process name `schedule-runner`) and stamps `schedule_id` from
  `MEIVA_SCHEDULE_ID` on its cycle event; a bind failure is reported without preventing the
  probe.
- **Error hysteresis (`should_write_failure`)**: Transient network or probe errors within the
  freshness window do not flap cards to error immediately, preserving previous good readings.
- **Rate limits (`UsageRateLimitedError`)**: A probe that sees HTTP 429 raises `UsageRateLimitedError` (a
  `UsageProbeError` subclass chosen from the status code); the DeepSeek, OpenAI and Anthropic
  probes do. `refresh_collector_once` turns it into
  `rate_limited` readings instead of `error` ones, and the writer keeps the card's previous value:
  the card goes to `warn`, the detail says it is rate limited and names the as-of instant, and
  `updated_at` is left alone (`stats.upsert(refresh_stamp=False)`) so the panel's age is the age of
  the data. A card that never held a reading gets a `—` / `warn` placeholder. Rate limits bypass
  the error hysteresis because the reading is known to be old.
- **Backoff (`backoff.py`)**: The round persists consecutive-rate-limit count and `not_before`
  in the schedule workspace's `state.json`. Only rate-limited cycles (`consecutive_rate_limits > 0`)
  set `not_before`; normal and non-rate-limited error cycles leave `not_before` unset (`null`) so
  the declarative `every` schedule owns normal cadence and `run-now` runs immediately. While backed
  off, fires before `not_before` exit without probing; each rate limit doubles the provider interval
  (`next_interval_s`, pure), capped at 120 minutes, and the first non-rate-limited cycle resets the
  count to `0` and clears `not_before`. The `plugin_collector_cycle`
  event reports such a cycle as `outcome="rate_limited"`, `reason="rate_limited"`. Other probe
  failures are still written as error cards and the cycle event stays `ok`. A cycle whose refresh
  raised was not rate limited either, so its next allowed probe also clears `not_before`.
- **Single writer (`stats.upsert`)**: Writes readings through `base.packages.plugins.surface.stats.upsert`,
  stamping `updated_by` with the machine name. Quota deadlines travel as labelled,
  timezone-aware instants alongside the reading. The sidebar counts down each window
  on the viewer's clock, exposes full local time in its tooltip, and shows awaiting
  refresh after a deadline. Passing a deadline does not prove quota has refreshed.
  Existing stored rows gain an empty deadline list until their next successful probe.
  Rate-limited and retained error readings keep their cached deadlines and reading
  timestamp; only a successful probe refreshes an existing measurement's age.

### 4. Process-scoped secret delivery

Collectors declare sensitive environment variable names via `secret_env_vars()` (e.g. `key_env`).
These names are stored in `schedules.secret_env_vars`. When the `ScheduleManager` launches a
single-round process:
- The daemon resolves secret values from the local `.env` and process environment.
- On split remote runners, the daemon dials the gateway's `GET /api/schedules/{id}/launch-env`
  using the machine's bearer token.
- The resolved secrets are merged directly into the child process environment (`env`),
  keeping process command-line arguments and database schedule rows clean of credentials.

### 5. Interactive CLI quota probes (`claude`, `antigravity`)

The collector starts the installed, unmodified `claude` or `agy` executable in a PTY
with a private temporary working directory. Claude's collector receives the same
`CLAUDE_CODE_OAUTH_TOKEN` setup-token setting as the Claude Code harness from
the unit's normal configuration boot. Claude uses its stored login when that
boot supplies no setup token. Antigravity uses its own stored login. The probe submits
`/usage` after the input shows that exact command.
Cleanup signals the CLI's process group and waits within the post-SIGKILL deadline
for the leader and any surviving members to exit, including reparented children.
A per-user file lock keeps two collectors for the same CLI from overlapping on one
machine. Startup, command entry and panel capture share a 35-second deadline, followed
by bounded process-group cleanup.

Claude's card shows the session and all-model weekly windows present in the panel.
Antigravity uses the Gemini Models and Claude and GPT model groups. Each available
reset is published as an instant. A disabled or absent window is omitted.

Before re-enabling an older CLI collector, remove its old credential selector fields
from `configs/meiva_usage/config.json` and set an interval of at least 15 minutes.
The `credentials_path` and `account_email` selectors are for the Codex collector.

### Host-local subscription balances

The Agent Host can show Codex, Claude Code, and Antigravity subscription windows
without the legacy statistics database. Assign each subscription to one Agent
Host in its `node.json`. Use a stable, opaque account ID for each provider
account across the cluster.

```json
{
  "subscription_balances": [
    {"provider": "codex", "account": "subscription-a"},
    {"provider": "claude", "account": "subscription-b"},
    {"provider": "antigravity", "account": "subscription-c"}
  ]
}
```

The local managed collector can publish a reading after obtaining the official
provider result. Run the publisher as the user who owns the Node home. Pass the
observation time from the collection and a freshness period suited to its
cadence.

```bash
.venv/bin/python -m meiva_builtins.plugins.meiva_usage.host_snapshot \
  --host-home /absolute/node-home --node example-node --provider codex \
  --account subscription-a --observed-at 2026-12-13T08:25:14Z --valid-minutes 30 \
  < /absolute/local-capture
```

Codex supplies the JSON result of `account/rateLimits/read`. Claude Code and
Antigravity can supply the rendered text of the official `/usage` panel, as
seen after terminal escape sequences have been applied. For the official
`agy usage --json` output from Antigravity CLI v1.5.22 or later, add
`--antigravity-json`. The original subscription profile must already be
authorized for that local invocation. The JSON importer accepts the two
subscription groups with percentages and known windows. Disabled windows and
counts stay unavailable. It ignores provider identities, display text, and
other response data. The publisher stores the numeric windows in the Host's private
`subscription-balances` directory. Use the existing, locally authorized
collection path for each provider. Opening Balances only reads these receipts.
It does not launch CLI processes, initiate login, or refresh provider
credentials. An unconfigured source or missing receipt stays unavailable.

An Agent Host using managed Claude subscription credentials can name one local active
Claude Code Agent as the source for a configured Claude balance:

```json
{
  "claude_balance_source": {
    "account": "subscription-b",
    "agent": "019b0f47-8303-7643-b4ec-a802df9f0edc"
  }
}
```

Use the Agent already authorized to use that exact subscription. The Host
records the five-hour and all-model weekly windows delivered with numeric
utilization by the official SDK during ordinary turns on that Agent. Model-specific
limits and paid overage are outside the balance. A merged receipt keeps the older
window's observation time and expires within 30 minutes. An SDK event is needed
before the first value appears. This source does not schedule a probe or change
the Claude Code statusline.

For a Codex account already bound to an approved, file-backed local CLI
profile, the managed job can collect without an intermediate capture file.
Pin the original executable and profile directory in the authorized job.
Confirm the effective profile already uses the file credential backend before
enabling the job. The separate app-server keeps that profile's credential
configuration and normal authorization lifecycle. It uses stdio and sends only
initialization and `account/rateLimits/read`. The collector does not enumerate
profiles, open credential files, or request login. An unsuccessful run
preserves the preceding observation and its freshness timestamp.

```bash
.venv/bin/python -m meiva_builtins.plugins.meiva_usage.host_snapshot \
  --host-home /absolute/node-home --node example-node --provider codex \
  --account subscription-a --valid-minutes 15 \
  --managed-codex-home /absolute/approved-codex-profile \
  --managed-codex-executable /absolute/approved-codex
```

See the [Codex App Server protocol](https://learn.chatgpt.com/docs/app-server)
and its [configuration reference](https://learn.chatgpt.com/docs/config-file/config-reference).

### 6. Organization admin cost probes (`openai`, `anthropic`)

For providers without a direct balance endpoint, `meiva_usage` polls their official Organization Admin Cost APIs:
- **OpenAI**: `GET /v1/organization/costs` paginated with daily buckets in direct USD dollars.
- **Anthropic**: `GET /v1/organizations/cost_report` paginated with daily buckets where amounts are in lowest currency units (cents, divided by 100 for USD).

Card formatting operates in two modes:
1. **30-day trailing spend (default)**: When `known_balance_usd` is not configured, the card displays 30-day cumulative spend (e.g. `$42.50 (30d)`) and today's spend in the detail line.
2. **Prepaid baseline subtraction**: When `known_balance_usd` and `balance_as_of` (`YYYY-MM-DD`) are both configured, the probe computes remaining prepaid credit by subtracting spend since `balance_as_of` from `known_balance_usd` (e.g. `$85.20 left`), entering `"warn"` status when remaining balance drops to $\le 10\%$ of baseline or $\le \$5.00$.
