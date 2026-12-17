# CLI Operator Surfaces

## Agent and context commands

- `meiva agents ls/timeline/send`: `ls [--query Q] [--limit N]` prints the agents the Node
  gateway knows as `alias / uuid / node / harness / generation` columns, filtered by a
  case-insensitive substring of those columns. `timeline ID [--limit N] [--after-id ID]` reads
  the agent's recent conversation as JSON; `--after-id` is the exclusive inbox cursor from a prior
  page. `send ID TEXT` delivers operator chat (`--source user`, the only provenance the gateway
  takes) and wakes an idle agent. A new send needs `--new-operation`, which prints its retry key
  before submission; after a lost response, repeat the send with `--client-message-id KEY` to
  recover the original delivery instead of sending twice.
- `meiva agents configure ID --model M [--harness H] [--reasoning-effort E] | --clear` changes the
  local Agent Host runtime for subsequent turns (`--clear` restores the birth configuration), and
  `meiva agents reconcile` records turn reconciliation on the local Agent Host.
- `meiva agents questions ID` / `meiva agents answer ID`: both read the agent's placement
  generation from the cluster live roster opened on that agent
  (`GET /api/chat/live/agents?focus=<uuid>`, the Chat UI's lookup, which lists an agent on any
  node and a hidden worker too) and use the placement-scoped questions route (the unscoped one
  serves only External MCP agents). An agent no node lists stops both verbs before anything is
  read or posted; the error names any node that did not answer. The gateway settles all of an agent's
  open questions in one submission, so `answer` takes one `--answer ID=TEXT` (a numbered reply) or
  `--skip ID` for every open question of that agent, or `--skip-all`, and posts them with the open
  set it just read; a partial cover exits 1 without posting, and a changed set (409) prints the
  latest ids and exits 1 with nothing settled. A new submission prints its `--operation-key KEY`;
  repeat it with that key to retry.
- `meiva memory init`: explicitly provisions the memory-pool checkout and
  the memory feature's templates. Branch validation runs here, never during converge or
  start.
- `meiva memory refresh`: refreshes the gateway Git checkout; the semantic index
  processes changes on the next indexer patrol. Pool consolidation
  runs on the gateway schedule through `schedules/memory-steward-schedule.py`
  and `meiva_builtins/features/memory/skills/scripts/{steward,arbiter_merge}.py`.
- `meiva memory search QUERY [--limit K] [--json]`: posts an authenticated search
  to the gateway. The human table preserves relative `path` values alongside
  tags and descriptions; JSON emits the gateway response's `results` list
  without converting paths or normalizing null and empty metadata.

## Node gateway operator commands

Set `--node-config` for a single invocation or `MEIVA_NODE_CLIENT_CONFIG` for
your shell. Each connection file addresses one host endpoint. Choose the
connection for the agent's current host.

```json
{
  "url": "http://127.0.0.1:8080",
  "token_file": "/absolute/path/to/node-gateway-token"
}
```

The client reads the Node gateway bearer from the specified regular file with
mode `0600`. Off-host gateways require HTTPS with a certificate the client
trusts. The gateway resolves an imported Agent number using the Host's
verified conversion manifest. Existing connection files may retain an optional
`aliases` map as a consistency check. A disagreement with the gateway fails
before the request reaches the Agent. Use a UUID to address an Agent whose
number is absent from the verified manifest.

```bash
meiva agents --node-config /absolute/path/to/connection.json ls
meiva agents --node-config /absolute/path/to/connection.json timeline 42 --limit 32
meiva agents --node-config /absolute/path/to/connection.json send 42 "Check in" --source user --client-message-id check-in-01
```

- `ls` lists active agents on this host and prints both identities where
  configured. Use `--query` to match a displayed column or `--limit` to cap rows.
- `timeline` accepts a configured numeric alias or a UUIDv7. It prints the
  Node timeline JSON page, ordered by inbox ID. Use its `next_after_id` as
  `--after-id` for the next page. The page size is 1 to 64 entries.
- `send` accepts the same targets and publishes operator chat with `--source user`.
  Choose and keep a `--client-message-id` before sending. After an ambiguous
  result, repeat the same message and key using the agent's current host;
  the JSON receipt reports the original inbox entry on replay.

Without a connection file, these three commands look for a local
`node-gateway.token` and, when one is found, use the Node gateway at
`http://127.0.0.1:8280`. Set `MEIVA_NODE_HOME` to select the token directory.
Otherwise the CLI looks in the agent host's home (`host/` under `MEIVA_HOME`,
default `~/.meiva/host`), then in `~/.meiva-node`, and then on mounted macOS
cutover volumes. Choose an explicit home if several mounted Node homes are
available. Commands use the legacy runtime when no local token is found.

## Harness attachment

- `meiva harness exec [--file PATH] [--handle H] [--agent-id N] [--session-id S]`: run one
  Python file (or stdin as `-`) inside a provider-harness attachment, so the script's
  `meiva.*` calls carry the agent identity the bridge registered. The handle defaults to
  `$MEIVA_HARNESS_HANDLE`, which is how the bridge hands it to the child; nothing is
  written to the workspace. The process holds one identity, so the script's first identity read
  reuses this attachment instead of nesting a second
  ([harness attach](../../../meiva/self/harness/docs/harness-attach.md)).

## Local and package operations

- `meiva pty freeze/status/resume`: host-wide PTY allocation gate.
- `meiva logs rotate`: top-level copytruncate rotation for service stdout and
  native backend logs at 64 MiB or a UTC-day boundary; zero-byte files are not
  rotated.
- `meiva logs retention`: local, non-recursive managed-log cleanup; legacy global
  14-day fallback or explicit family tiers across service and native archives;
  open handles are excluded.
- `meiva mcp add/list/remove/enable/disable`: the machine MCP config and the enable overlay
  ([MCP](../../../meiva/mcps/docs/mcps.md)).
- `meiva skill update/scan`
- `meiva schedules ls/get/start/stop/run-now/delete/runs/logs`: a client of the Node gateway's
  `/api/schedules`, connected the same way as `meiva agents`. Every verb but `ls` takes the
  `host:scope:scope_agent:id` key that `ls` prints; `delete` takes external schedules only.
- `meiva observability status/render` (short alias `meiva obs`; the former `lgtm`
  verb and the `on`/`off` toggle are retired): reads this host's observability stack (its
  marker, containers and readiness probes) and renders the meiva-ops dashboard. The runtime
  tree stays `$MEIVA_HOME/lgtm/`.
