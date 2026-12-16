# meiva_usage — Usage and Balance Probes

## What is it

`meiva_usage` is a built-in plugin that reads account balances, credit limits and usage
windows from LLM providers (`claude`, `codex`, `antigravity`, `deepseek`, `openai`,
`anthropic`). Its live surface is the host-local subscription balance publisher
(`host_snapshot.py`), which records provider windows in an Agent Host's private store.

The scheduled Postgres collector that wrote `plugin_stats` cards (the schedules face,
the stats face, the runner, its card store and its rate-limit backoff) is retired. The
probes and the collector configuration stay.

## Architecture & Components

### 1. Collector configuration (`default_config.py`)

`UsageConfig` carries a tuple of `CollectorConfig` items scoped as `cluster-pinned`:
- `provider`: One of `claude`, `codex`, `antigravity`, `deepseek`, `openai`, `anthropic`.
- `machine`: Cluster machine the collector is assigned to.
- `interval_minutes`: Polling cadence in minutes. The default and minimum for `claude` and
  `antigravity` are 15 minutes because each poll starts an interactive CLI and opens its quota panel.
- `key_env`: Environment variable name supplying the provider API key (e.g. `DEEPSEEK_API_KEY`, `OPENAI_ADMIN_KEY`, `ANTHROPIC_ADMIN_KEY`).
- `credentials_path`: Codex home directory override.
- `account_email`: Account identifier (for Codex RPC multi-account selectors).
- `known_balance_usd`: Optional prepaid dollar baseline for `openai` and `anthropic` cost collectors.
- `balance_as_of`: Optional UTC ISO date (`YYYY-MM-DD`) anchoring the prepaid baseline; spend on or after this date is subtracted from `known_balance_usd`.

Validation checks each collector's card IDs (`stat_cards()`); an Antigravity collector owns
two IDs, `<id>-gemini` and `<id>-claude-gpt`.

### 2. Probes (`probes/`)

`probe_collector` dispatches one probe for a collector and returns its readings. A probe that
sees HTTP 429 raises `UsageRateLimitedError` (a `UsageProbeError` subclass chosen from the
status code); the DeepSeek, OpenAI and Anthropic probes do.

### 3. Interactive CLI quota probes (`claude`, `antigravity`)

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

### 4. Organization admin cost probes (`openai`, `anthropic`)

For providers without a direct balance endpoint, `meiva_usage` polls their official Organization Admin Cost APIs:
- **OpenAI**: `GET /v1/organization/costs` paginated with daily buckets in direct USD dollars.
- **Anthropic**: `GET /v1/organizations/cost_report` paginated with daily buckets where amounts are in lowest currency units (cents, divided by 100 for USD).

Card formatting operates in two modes:
1. **30-day trailing spend (default)**: When `known_balance_usd` is not configured, the card displays 30-day cumulative spend (e.g. `$42.50 (30d)`) and today's spend in the detail line.
2. **Prepaid baseline subtraction**: When `known_balance_usd` and `balance_as_of` (`YYYY-MM-DD`) are both configured, the probe computes remaining prepaid credit by subtracting spend since `balance_as_of` from `known_balance_usd` (e.g. `$85.20 left`), entering `"warn"` status when remaining balance drops to $\le 10\%$ of baseline or $\le \$5.00$.
