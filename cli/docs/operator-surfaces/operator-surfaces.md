# CLI Operator Surfaces

## Agent and context commands

- `meiva agents ls/timeline/send`: `ls [--query Q] [--limit N]` prints every agent in the
  cluster, whatever its harness and including agents hidden from the user's chat list, as
  `alias / uuid / node / harness / visible / label` columns (`-` for no label), filtered by a
  case-insensitive substring of those columns. The host it asks adds each peer's own rows; a peer
  that does not answer within the roster deadline is named on stderr as `incomplete: <node>`.
  Malformed rows are reported on stderr and the valid rows still appear.
  It prints every match unless `--limit N` is given; a truncated listing says on stderr how many
  agents it left out. `timeline ID [--limit N] [--after CURSOR]` reads
  the agent's recent conversation as JSON; `--after` is the opaque cursor from the response's
  `next_cursor`. `send ID TEXT` delivers operator chat (`--source user`, the only provenance the gateway
  takes) and wakes an idle agent. Every send is appended to the agent's pending queue in arrival
  order. The default `steer` also asks a running turn to take all pending messages together at its
  next tool-call boundary, in arrival order (earlier `queue` messages included); `--queue` only
  enqueues, so the message waits for the next `steer` or the turn's end. Messages arriving after
  a flush stay pending until the next `steer` or turn end. When the agent is idle, pending
  messages start one turn together; when a turn ends, all still-pending messages start the next
  turn together in arrival order. A new send needs `--new-operation`, which prints its retry key
  before submission; after a lost response, repeat the send with `--client-message-id KEY` to
  recover the original delivery instead of sending twice.
- `meiva agents label ID TEXT` sets the label an agent shows everywhere: `ls`, the web roster,
  timeline sender names, the agent-facing `list_agents` and the agent's own ID note; `""`
  clears it. The host that runs the agent is the only writer: the gateway routes the call there
  (this node, a peer through its operator relay, or the External MCP bridge), so another node's
  roster shows the new label from the next read. The agent can update the same field with
  MCP `set_label(caller, label)`, where `caller` is its UUID. The last write wins. The label is
  at most 256 printable characters; the command prints `uuid / label` as the host stored it.
- `meiva agents configure ID --model M [--harness H] [--reasoning-effort E] | --clear` changes the
  agent's runtime for subsequent turns (`--clear` restores the birth configuration), and
  `meiva agents reconcile` / `meiva agents settle` resolve a quarantined turn. All three post to
  the local Agent Host, which serves them on the host that runs the agent: this node, or another
  node through its operator relay (a peer on an older release refuses the relayed action).
  Reconcile and settle select the turn by agent and `--inbox-id` alone and work on the agent's
  quarantined turn. `timeline` and `send` print the host's JSON as it is.
- `meiva agents questions ID` / `meiva agents answer ID`: `ID` is the agent's number or UUID,
  sent as typed. The host resolves a number, finds where the agent lives (this node, another
  node through its operator relay, or the External MCP bridge) and serves it there; the CLI
  reads no roster. An agent
  no node hosts is the gateway's `404`; `503` means a peer that may host it did not answer. The
  gateway settles all of an agent's open questions in one submission, so `answer` takes one
  `--answer ID=TEXT` (a numbered reply) or `--skip ID` for every open question of that agent, or `--skip-all`, and posts them with the open
  set it just read; a partial cover exits 1 without posting, and a changed set (409) prints the
  latest ids and exits 1 with nothing settled. A new submission prints its `--operation-key KEY`
  (a `node-send-v2:` operator key); repeat it with that key to retry.
- `meiva memory init [--remote GIT_URL | --keep-local]`: explicitly provisions the memory-pool
  checkout and the memory feature's templates. A new remote-backed pool needs `--remote`;
  `--keep-local` keeps the pool on this machine. The command reads no environment or `.env`. Branch validation runs here, never during host start or service startup.
  Memory search is the agent SDK's `meiva.memory.search(...)` (through the host SDK socket), not
  a CLI verb. Pool consolidation runs when the host's `memory-arbiter` node schedule wakes the
  arbiter agent, which uses `meiva_builtins/features/memory/skills/scripts/{steward,arbiter_merge}.py`.

## Node gateway operator commands

Set `--node-config` for a single invocation or `MEIVA_NODE_CLIENT_CONFIG` for
your shell. Each connection file addresses one host endpoint. Any enrolled
host serves every agent of the cluster: the host relays the call to the agent's
current host, so the connection need not follow the agent.

```json
{
  "url": "http://127.0.0.1:8080",
  "token_file": "/absolute/path/to/node-gateway-token"
}
```

The client reads the Node gateway bearer from the specified regular file with
mode `0600`. Off-host gateways require HTTPS with a certificate the client
trusts. Every verb takes an agent by number or UUID and sends it as typed; the
host resolves a number (an imported Agent number through the Host's verified
conversion manifest) and answers `404` for one it does not list. Use a UUID to
address an Agent whose number is absent from the manifest. Connection files
carry only `url` and `token_file`; the former `aliases` map is gone and a file
that still has it is refused.

```bash
meiva agents --node-config /absolute/path/to/connection.json ls
meiva agents --node-config /absolute/path/to/connection.json timeline 42 --limit 32
meiva agents --node-config /absolute/path/to/connection.json send 42 "Check in" --source user --client-message-id check-in-01
```

- `ls` lists active agents on this host and prints both identities where
  configured. Use `--query` to match a displayed column or `--limit` to cap rows.
- `timeline` accepts a configured numeric alias or a UUIDv7. It prints the
  Node timeline JSON page, ordered by each row's timeline key. Use its
  `next_cursor` as `--after` for the next page. The page size is 1 to 64 entries.
- `send` accepts the same targets and publishes operator chat with `--source user`. It defaults
  to `steer`, flushing all pending messages together into the running turn at its next tool-call
  boundary in arrival order; pass `--queue` to only enqueue, so the message waits for the next
  `steer` or the turn's end. With no running turn both start the pending queue as one turn, in
  arrival order.
  Choose and keep a `--client-message-id` before sending. After an ambiguous
  result, repeat the same message and key; the JSON receipt reports the
  original inbox entry on replay.

Without a connection file, these three commands look for a local
`node-gateway.token` and, when one is found, use the Node gateway at
`http://127.0.0.1:8280`. Set `MEIVA_NODE_HOME` to select the token directory.
Otherwise the CLI looks in the agent host's home (`host/` under `MEIVA_HOME`,
default `~/.meiva/host`). With no connection file and no
local token the command is a usage error that says how to name one.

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
- `meiva skill scan`
- `meiva schedules ls/get/start/stop/run-now/delete/runs/logs`: a client of the Node gateway's
  `/api/schedules`, connected the same way as `meiva agents`. Every verb but `ls` takes the
  `host:scope:scope_agent:id` key that `ls` prints; `delete` removes the schedule. `ls` reports
  on stderr each unreachable host and each scope it could not list, with the reason.
