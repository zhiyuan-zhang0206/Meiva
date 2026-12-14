# CLI Operator Surfaces

## Agent and context commands

- `meiva agents ls/get/timeline/inbox/send/interrupt/compact/restart/release/hide/unhide/transfer`: `ls` renders the
  authenticated agent summary projection as stable `id / status / machine /
  display_to_user / label` columns. The directory includes visible and hidden agents by default.
  Use `--visible` or `--hidden` to filter by visibility. `get ID [--json]`
  prints one agent's status, machine, harness and activity clocks (`GET /api/agents/{id}`).
  `inbox ID [--status pending|claimed|done] [--kind K] [--source S] [--hours H] [--limit N]
  [--full] [--json]` reads the agent's inbound queue, newest first (`GET
  /api/agents/{id}/inbound`): every status and kind, not only what is still queued; content is a
  200-character preview unless `--full`; one agent's rows only, never a content search across
  agents. `timeline` reads standing context and recent conversation items. `send` delivers a chat
  message and wakes an idle agent and requires explicit
  `--source` provenance (`user`, `external_agent:<subject>[:<instance>]`,
  `shell:N`, `watcher:N`, or `schedule:N`;
  [external caller provenance](../../../base/agents/messages/docs/external_caller.md)).
  `restart` requires `--message TEXT`. `transfer --to MACHINE` requires
  `--message TEXT | --no-message` and a caller-chosen `--operation-key KEY`. `interrupt` requires
  `--message TEXT` (and `--source`) and `compact` takes neither. `transfer` relocates an idle
  native agent and its workspace across machines and refuses running agents with
  409. `hide` and `unhide` change sidebar visibility.
  `release <id> [--hide]` is an operator recovery command that closes the resident harness and
  owned shells and cancels owner-bound schedules according to their policy. A later message
  wakes the same agent. Retain the transfer key before sending. After a lost response, repeat the same transfer with
  the original `--operation-key KEY` to recover its result
  ([agent transfer](../../../gateway/agents/docs/agent-transfer.md)).
- `meiva questions list/answer/skip`: the gateway settles all of an agent's open questions in one
  submission, so `answer --agent N` takes one `--answer ID=TEXT` (a numbered reply) or `--skip ID`
  for every open question of that agent and posts them with the open set it just read; a partial
  cover exits 2 without posting, and a changed set (409) prints the latest ids and exits 1 with
  nothing settled. `skip --agent N` skips every open question of that agent after confirmation
  (`--force` skips confirmation). A submission is one
  keyed attempt (`principal-v1`) with a fresh key per invocation.
- `meiva memory init`: explicitly provisions the memory-pool checkout and
  plugin-owned templates. Branch validation runs here, never during converge or
  start.
- `meiva memory refresh`: refreshes the gateway Git checkout; the semantic index
  processes changes on the next indexer patrol. Pool consolidation
  runs on the gateway schedule through `schedules/memory-steward-schedule.py`
  and `meiva_builtins/plugins/meiva_memory/skills/scripts/{steward,arbiter_merge}.py`.
- `meiva memory search QUERY [--limit K] [--json]`: posts an authenticated search
  to the gateway. The human table preserves relative `path` values alongside
  tags and descriptions; JSON emits the gateway response's `results` list
  without converting paths or normalizing null and empty metadata.

## Node gateway operator commands

Set `--node-config` for a single invocation or `MEIVA_NODE_CLIENT_CONFIG` for
your shell. Each connection file addresses one owner endpoint. Choose the
connection for the agent's current owner.

```json
{
  "url": "http://127.0.0.1:8080",
  "token_file": "/absolute/path/to/node-gateway-token"
}
```

The client reads the Node gateway bearer from the specified regular file with
mode `0600`. Off-host gateways require HTTPS with a certificate the client
trusts. The gateway resolves an imported Agent number using the Owner's
verified conversion manifest. Existing connection files may retain an optional
`aliases` map as a consistency check. A disagreement with the gateway fails
before the request reaches the Agent. Use a UUID to address an Agent whose
number is absent from the verified manifest.

```bash
meiva agents --node-config /absolute/path/to/connection.json ls
meiva agents --node-config /absolute/path/to/connection.json timeline 42 --limit 32
meiva agents --node-config /absolute/path/to/connection.json send 42 "Check in" --source user --client-message-id check-in-01
```

- `ls` lists active agents on this owner and prints both identities where
  configured. Use `--query` to match a displayed column or `--limit` to cap rows.
- `timeline` accepts a configured numeric alias or a UUIDv7. It prints the
  Node timeline JSON page, ordered by inbox ID. Use its `next_after_id` as
  `--after-id` for the next page. The page size is 1 to 64 entries.
- `send` accepts the same targets and publishes operator chat with `--source user`.
  Choose and keep a `--client-message-id` before sending. After an ambiguous
  result, repeat the same message and key using the agent's current owner;
  the JSON receipt reports the original inbox entry on replay.

Without a connection file, these three commands look for
`run/meiva-root/stand-down.json` in the legacy `MEIVA_HOME` (default `~/.meiva`).
On a stood-down host, a local `node-gateway.token` selects the Node gateway at
`http://127.0.0.1:8280`. Set `MEIVA_NODE_HOME` to select the token directory.
Otherwise the CLI looks in `~/.meiva-node` and then on mounted macOS cutover
volumes. Choose an explicit home if several mounted Node homes are available.
Commands use the legacy runtime when there is no stand-down marker or local token.

## Read-only cluster queries

These verbs are thin clients of the gateway's read routes: they forward the filters you name,
print a table (or `--json`, the gateway's response unchanged) and leave windows and page sizes to
the gateway. A refusal prints the gateway's reason on stderr and exits 1. None of them touches the
database or takes a free-form query; an agent that needs an answer from cluster data uses these
instead of SQL or hand-built HTTP calls.

- `meiva events ls [--category audit|telemetry|log] [--name EVENT] [--agent ID] [--trace ID]
  [--machine M] [--level L] [--tier T] [--hours H | --from ISO --to ISO] [--limit N]
  [--total] [--json]`: newest-first slice of the unified event stream
  (`GET /api/events`). Without a window the gateway reads the last 24 hours. Audit events are
  permanent; telemetry and log events are the last seven days. A page that has older events
  ends with the `--to` that asks for the next one.
- `meiva events count --by event_name|machine|level|agent_id|category` plus the same filters:
  the matching events counted per value of one dimension, largest group first
  (`GET /api/events/counts`; the stores count under the events read timeout, and a window with
  more than 1000 distinct values is refused).
- `meiva metrics agents [--days N] [--json]`: one row per agent over the last
  N days (cost, calls, tokens, cache hit), costliest first
  (`GET /api/metrics/agents`; the aggregation runs in the gateway's SQL over the usage ledger).
- `meiva stats [--hours 0|1|6|24|72|168|720] [--json]`: the fleet's tokens, cost (API and
  subscription), warning and error totals over a window, then the plugin status cards such as
  provider balances (`GET /api/stats/dashboard`; `0` is the last five minutes).
## Harness attachment

- `meiva harness exec [--file PATH] [--handle H] [--agent-id N] [--session-id S]`: run one
  Python file (or stdin as `-`) inside a provider-harness attachment, so the script's
  `meiva.*` calls carry the agent identity the bridge registered. The handle defaults to
  `$MEIVA_HARNESS_HANDLE`, which is how the bridge hands it to the child; nothing is
  written to the workspace. The process holds one identity, so the script's first identity read
  reuses this attachment instead of nesting a second
  ([harness attach](../../../meiva/self/harness/docs/harness-attach.md)).

## Local and package operations

- [`meiva config get/set/unset`](../config.md)
- `meiva pty freeze/status/resume`: host-wide PTY allocation gate.
- `meiva logs rotate`: top-level copytruncate rotation for service stdout and
  native backend logs at 64 MiB or a UTC-day boundary; zero-byte files are not
  rotated.
- `meiva logs retention`: local, non-recursive managed-log cleanup; legacy global
  14-day fallback or explicit family tiers across service and native archives;
  open handles are excluded.
- `meiva mcp ...`: isolated environments at `$MEIVA_HOME/mcps/`
  ([MCP](../../../meiva/mcps/docs/mcps.md)).
- `meiva plugins ...`
- `meiva skill install/update/upgrade/enable/disable/register/scan`
- `meiva schedules ls/get/create/update/delete/provision/start/stop/restart/logs/runs`:
  provision creates the built-in schedules from `schedules/manifest.json` and
  also runs at every schedule-manager start;
  it creates missing rows and resyncs a built-in row whose script differs from the template.
  `meiva schedules verify` reads each stored script through the gateway (which must be
  reachable; `--rows-file` and `--check-file` read none, and `--rows-file` overlays
  `schedules/manifest.json` templates for built-in rows that `up` resyncs) and checks its imports, the names
  it reads and its calls into repo code in this checkout. Each script is checked by its own child
  interpreter; half this host's CPUs of them run at once and the verdicts keep the stored order.
- `meiva observability on/off/status/render` (short alias `meiva obs`; the former `lgtm`
  verb is retired): observability-stack toggle on this host, represented by its marker and
  native lifecycle. The runtime tree stays `$MEIVA_HOME/lgtm/`.

## Public client wire proof

[Public client wire contracts](public-client-wire.md)
own the client test layout, actual gateway profile and HTTP listener, lexical
resource lifetime, parser/provenance errors and retained native verification.
