# CLI User Surfaces

## Agent and context commands

- `meiva agents path 42` prints the absolute workspace of an agent on this Host, using the
  same agent roster as `ls`. Supply its numeric alias or UUID. Remote agents name their Host on
  stderr, Cloud agents have no local workspace, and failures leave stdout empty.

- `meiva agents ls/timeline/send`: `ls [--query Q] [--limit N]` prints every agent in the
  cluster, whatever its harness and including agents hidden from the user's chat list, as
  `alias / uuid / node / harness / visible / label / last_active_at / after_turn` columns (`-` for no
  label or no recorded activity; `visible` is whether the user sees the Agent now; `after_turn` is the
  harness, model and effort that apply when the running turn ends), filtered by a
  case-insensitive substring of every column but the last two. The host it asks adds each peer's own rows; a peer
  that does not answer within the roster deadline is named on stderr as `incomplete: <node>`.
  Malformed rows are reported on stderr and the valid rows still appear.
  It prints every match unless `--limit N` is given; a truncated listing says on stderr how many
  agents it left out. `timeline ID [--limit N] [--after CURSOR]` reads
  the agent's recent conversation as JSON; `--after` is the opaque cursor from the response's
  `next_cursor`. `send ID TEXT` delivers user chat (`--source user`, the only provenance the Host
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
  clears it. The host that runs the agent is the only writer: the Host routes the call there
  (this node, a peer through its user relay, or the External MCP bridge), so another node's
  roster shows the new label from the next read. The agent can update the same field with
  MCP `set_label(caller, label)`, where `caller` is its UUID. The last write wins. The label is
  at most 256 printable characters; the command prints `uuid / label` as the host stored it.
- `meiva agents hide ID [ID ...] [--json]` / `meiva agents unhide ID [ID ...] [--json]` updates
  one or more agents' user chat-list visibility through `POST /api/agents/{agent}/view`
  (`set_chat_visibility`). Each `ID` is an agent alias or UUIDv7, resolved by the host. Text mode
  prints `uuid / hidden` or `uuid / visible` per succeeded target; `--json` prints a JSON array of
  `ChatViewReceipt` payloads on stdout. Failures are reported per target on stderr, remaining
  targets are still processed, and the command exits 1 if any target fails.
- `meiva agents fleet-activity [--since ISO] [--since-host HOST=ISO ...] [--exclude-agent UUID ...] [--no-messages] [--limit-per-host N] [--top-agents N] [--failed-turns N] [--json]`
  reads user messages (`user` / `question_answer`), newly spawned agents, turn counts, clamped
  active work seconds, LLM usage/cost aggregates, top agent summaries, and failed turn samples
  over one half-open UTC window `(since, effective_until]` per reachable host through
  `POST /api/fleet/activity` (read-only; offline peers are listed in `unavailable_hosts` and printed
  on stderr as `incomplete: <host>` in text mode). `--since-host` overrides `--since` for the named
  host. `--json` prints the `FleetActivitySnapshot` payload, including per-host `host_watermarks`.
- `meiva agents configure ID` changes the agent's runtime between turns. Use `--model M` with
  optional `--harness H` and `--reasoning-effort E`, or use `--clear` to restore the birth
  configuration. Add `--message` to resume when the change applies. A quiet change waits for
  the next inbox input. During a turn the change is saved, stderr says so, and it applies when
  the turn ends. It posts to
  the local Agent Host, which serves it on the host that runs the agent: this node, or another
  node through its user relay (a peer on an older release refuses the relayed action).
- `meiva agents transfer ID --to MACHINE --message REASON` moves an Agent and its history to
  another machine, or says why not; `meiva agents transfer ID --cancel` keeps an Agent whose
  committed move cannot be finished. See
  [moving an Agent](../../../agent_host/moving/docs/moving.md).
  `timeline` validates the complete host timeline page and prints the host's
  JSON as it is; `send` prints the host's receipt JSON.
- `meiva agents questions ID` / `meiva agents answer ID`: `ID` is the agent's number or UUID,
  sent as typed. The host resolves a number, finds where the agent lives (this node, another
  node through its user relay, or the External MCP bridge) and serves it there; the CLI
  reads no roster. An agent
  no node hosts is the Host's `404`; `503` means a peer that may host it did not answer. The
  Host settles all of an agent's open questions in one submission, so `answer` takes one
  `--answer ID=TEXT` (a numbered reply) or `--skip ID` for every open question of that agent, or `--skip-all`, and posts them with the open
  set it just read; a partial cover exits 1 without posting, and a changed set (409) prints the
  latest ids and exits 1 with nothing settled. A new submission prints its `--operation-key KEY`
  (a `node-send-v2:` user key); repeat it with that key to retry.
- `meiva memory init [--remote GIT_URL | --keep-local]`: explicitly provisions the memory-pool
  checkout and the memory feature's templates. A new remote-backed pool needs `--remote`;
  `--keep-local` keeps the pool on this machine. The command reads no environment or `.env`. Branch validation runs here, never during host start or service startup.
  Memory search is the agent SDK's `meiva.memory.search(...)` (through the host SDK socket), not
  a CLI verb. Pool consolidation runs when the host's `memory-arbiter` node schedule wakes the
  arbiter agent, which uses `meiva_builtins/features/memory/skills/scripts/{steward,arbiter_merge}.py`.

## Node user commands

`meiva agents` and `meiva schedules` talk to this machine's host only; the host
forwards a call for an agent or schedule of another host. The client discovers
the local host from its home: `MEIVA_NODE_HOME` when set, else
`<user_home>/.meiva/host` (`base.paths.host_home`); `MEIVA_HOME` is not read. It
reads `<host_home>/meiva.token` (a regular file with mode `0600`) and takes the
host API browser port from that home's `host.json` (`deploy.browser_port`). A home
whose `host.json` is missing or has no `deploy` section is an error, and nothing is
sent: the command never guesses a port.
With no `meiva.token` the command is a usage error that says how to name a home.
A machine that runs no host cannot use these commands.

Every verb takes an agent by alias or UUID and sends it as typed; the host
resolves an alias from its own alias table and answers `404` for one it does not
hold. An Agent without an alias is addressed by UUID.

```bash
meiva agents ls
meiva agents timeline 42 --limit 32
meiva agents send 42 "Check in" --source user --client-message-id check-in-01
```

- `ls` lists active agents on this host and prints both identities where
  configured. Use `--query` to match a displayed column or `--limit` to cap rows.
- `timeline` accepts a configured numeric alias or a UUIDv7. It prints the
  Node timeline JSON page, ordered by each row's timeline key. Use its
  `next_cursor` as `--after` for the next page. The page size is 1 to 64 entries.
- `send` accepts the same targets and publishes user chat with `--source user`. It defaults
  to `steer`, flushing all pending messages together into the running turn at its next tool-call
  boundary in arrival order; pass `--queue` to only enqueue, so the message waits for the next
  `steer` or the turn's end. With no running turn both start the pending queue as one turn, in
  arrival order.
  Choose and keep a `--client-message-id` before sending. After an ambiguous
  result, repeat the same message and key; the JSON receipt reports the
  original inbox entry on replay.

## Local and package operations

- `meiva root install [--root-bin PATH] [--allow-non-aqua]` / `status [--json]` / `uninstall`:
  manage the resident Rust supervisor from a logged-in macOS Aqua GUI Terminal session.
  The unit runs `<host_home>/current/rust-bin/meiva-host-root` by default. To install before the
  first release, pass the absolute path to a built `meiva-host-root` executable from a checkout
  with Meiva installed. After the first update, reinstall from the selected release so the unit
  follows later releases.
- `meiva start [--hosts ...|--all] [--timeout-s FLOAT] [--skip-bridges] [--json]`,
  `meiva stop [--hosts ...|--all] [--timeout-s FLOAT] [--force] [--skip-bridges] [--json]`, and
  `meiva update [--hosts ...|--all] [--repo PATH] --ref REF [--stage-only | --activate-only] [--force] [--skip-bridges] [--timeout-s FLOAT] [--json]`:
  lifecycle and release commands talking strictly to `meiva-root` over HTTP with
  `Authorization: Bearer <meiva.token>`. They act on this host, or on the hosts `host.json`
  names in `peer.endpoints` (port replaced by `deploy.root_port`, default `18283`).
  `meiva update` packs one deterministic `.tar.gz` archive, stages all targets in parallel
  (fail-closed: aborts without activating any host if any stage fails) and activates remote
  hosts before the local host. It works both while running and while stopped.
  `--stage-only` and `--activate-only` are mutually exclusive: `--activate-only` skips
  packing, uploading, and `/root/v1/stage` to activate a previously staged release directly;
  `--repo` is required unless `--activate-only` is given with a full 40-char commit SHA or
  `rel-<10hex>`.
  `meiva start` runs the services as `host.json` describes them now; after an edit, stop first
  ([runbook](../../../../docs/conventions/runbook.md#changing-hostjson)).
- `meiva fleet status [--hosts ...] [--json]`: health and releases of local and peer hosts. It shows the release each host runs
  and says when they differ.
- `meiva logs rotate`: top-level copytruncate rotation for service stdout and
  native backend logs at 64 MiB or a UTC-day boundary; zero-byte files are not
  rotated.
- `meiva logs retention`: local, non-recursive managed-log cleanup; legacy global
  14-day fallback or explicit family tiers across service and native archives;
  open handles are excluded.
- `meiva mcp add/list/remove/enable/disable`: the machine MCP config and the enable overlay
  ([MCP](../../../../meiva/mcps/docs/mcps.md)).
- `meiva skill scan`
- `meiva schedules ls/get/start/stop/run-now/delete/runs/logs`: a client of the Node's
  `/api/schedules`, connected the same way as `meiva agents`. `ls` hides `completed` and
  `cancelled` rows unless `--all` is passed; `ls`, `get`, `runs`, and `logs` accept `--json`.
  Every verb but `ls` takes the `host:scope:scope_agent:id` key that `ls` prints; `delete`
  removes the schedule. `ls` reports on stderr each unreachable host and each scope it could not
  list, with the reason.
