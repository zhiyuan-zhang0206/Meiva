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
- `interval_minutes`: Polling cadence in minutes.
- `key_env`: Environment variable name supplying the provider API key (e.g. `DEEPSEEK_API_KEY`, `OPENAI_ADMIN_KEY`, `ANTHROPIC_ADMIN_KEY`).
- `credentials_path`: Explicit credentials JSON path (for Claude session tokens or OAuth tokens).
- `keychain_account`: macOS Keychain account identifier (for reading Claude CLI OAuth credentials).
- `account_email`: Account identifier (for Antigravity or Codex RPC multi-account selectors).
- `oauth_client_id_env` / `oauth_client_secret_env`: Process environment variable names for OAuth flows.
- `known_balance_usd`: Optional prepaid dollar baseline for `openai` and `anthropic` cost collectors.
- `balance_as_of`: Optional UTC ISO date (`YYYY-MM-DD`) anchoring the prepaid baseline; spend on or after this date is subtracted from `known_balance_usd`.

### 2. Declarative faces

- **UI stats face (`ui_stats.py`)**:
  Contributes `tuple[StatCardSpec, ...]` for all collectors with `enabled=True`. Evaluated
  dynamically against the current `UsageConfig`, generating status cards rendered by the gateway
  in `/api/ui/contributions`. For `antigravity` collectors, each enabled collector contributes two
  distinct cards (`<id>-gemini` labeled `<label> · Gemini` and `<id>-claude-gpt` labeled
  `<label> · Claude & GPT`), populated from a single `retrieveUserQuotaSummary` poll per cycle.
  Other providers contribute a single card (`<id>`).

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
- **Telemetry binding**: Binds the runner's event pipeline for the round
  (`init_gateway_process`, process name `schedule-runner`) and stamps `schedule_id` from
  `MEIVA_SCHEDULE_ID` on its cycle event; a bind failure is reported without preventing the
  probe.
- **Error hysteresis (`should_write_failure`)**: Transient network or probe errors within the
  freshness window do not flap cards to error immediately, preserving previous good readings.
- **Rate limits (`UsageRateLimitedError`)**: A probe that sees HTTP 429 raises `UsageRateLimitedError` (a
  `UsageProbeError` subclass chosen from the status code, never from message text); the claude,
  deepseek, openai, anthropic and antigravity probes do. `refresh_collector_once` turns it into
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
- **Claude token expiry**: `probe_claude` does not call the usage API with an access token whose
  `expiresAt` has passed (an unknown expiry is still tried). It reports `Claude access token
  expired; waiting for Claude Code to refresh it`: Claude Code refreshes its own token the next
  time it runs. The `claude-auth-keepalive` schedule (see `schedules/README.md`) runs the CLI once
  every six hours so the login does not lapse through disuse. There is no official figure for how
  long an access token lives, so on an idle machine the card can still briefly show "waiting for
  Claude Code to refresh it" between two keepalive runs. Manager recovery runs one overdue slot,
  without replaying every missed six-hour window. This
  plugin never refreshes the token itself, because the refresh token is single-use and a second
  refresher would race the CLI for it. A real 401/403 keeps the `sign in again` message.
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

### 5. Organization admin cost probes (`openai`, `anthropic`)

For providers without a direct balance endpoint, `meiva_usage` polls their official Organization Admin Cost APIs:
- **OpenAI**: `GET /v1/organization/costs` paginated with daily buckets in direct USD dollars.
- **Anthropic**: `GET /v1/organizations/cost_report` paginated with daily buckets where amounts are in lowest currency units (cents, divided by 100 for USD).

Card formatting operates in two modes:
1. **30-day trailing spend (default)**: When `known_balance_usd` is not configured, the card displays 30-day cumulative spend (e.g. `$42.50 (30d)`) and today's spend in the detail line.
2. **Prepaid baseline subtraction**: When `known_balance_usd` and `balance_as_of` (`YYYY-MM-DD`) are both configured, the probe computes remaining prepaid credit by subtracting spend since `balance_as_of` from `known_balance_usd` (e.g. `$85.20 left`), entering `"warn"` status when remaining balance drops to $\le 10\%$ of baseline or $\le \$5.00$.

### 6. Antigravity dual-pool quota architecture

Antigravity operates two distinct rate-limit quota pools:
1. **Gemini Models** (`gemini-weekly`, `gemini-5h` windows).
2. **Claude and GPT models** (`3p-weekly`, `3p-5h` windows).

The upstream `POST https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary`
endpoint requires a 3-segment subclient `User-Agent` (`antigravity/hub/2.36.0 <os>/<arch>`) to include
Gemini Models alongside 3P models in the response.

Each scheduled `antigravity` collector executes one poll per cycle and populates two declared status cards:
- `<id>-gemini` (`<label> · Gemini`): displays remaining weekly and session percentages for Gemini models.
- `<id>-claude-gpt` (`<label> · Claude & GPT`): displays remaining weekly and session percentages for Claude & GPT models.

Readings are written to `plugin_stats` independently, ensuring individual pool warnings (`"warn"`) or missing pool errors (`"error"`) do not degrade the other pool's healthy status. Error hysteresis (`should_write_failure`) applies independently per card ID.
