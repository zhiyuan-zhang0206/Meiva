# Cluster vocabulary

One concept has one word. This page is the single source for the words that name the
Meiva agent stack, the machines of a cluster and the processes on them. It maps retired names
to their replacements and the owners who rename them, and explains the lint that keeps retired names
from growing. [Why these words](../../decisions/runtime/hosts/2026-12-18-cluster-machine-is-a-host.md).

## The words

| Concept | Word | Retired |
|---|---|---|
| A machine in the cluster, with its `~/.meiva/host` home, `host.json` and `host.db` | **host** | node, machine |
| The Meiva process on a host, which serves the host API on `:8280` | **`agent_host`**, or "the host runtime"; only where it must be told apart from the host | — |
| Another host, seen from this one | **peer**; a role of a host, not another kind of thing | peer node, remote machine |
| A network address: an IP, DNS or tailnet name, with or without a port | **address** or **endpoint** | host |
| Node.js | **node** (`node_bin`, `node_modules`) | — |
| A process or app that runs directly on the operating system | **native** | — |
| The layer above every harness that makes each agent a Meiva agent | **Meiva Meta-Harness (MMH)** | — |
| The program that runs one agent's loop | **harness** | — |
| Meiva's own harness under MMH (`harness="meiva"`) | **Meiva Harness (MH)** (`MeivaHarness*`, `meiva_harness_*`) | native |
| An agent whose harness process a host supervises | **hosted agent** | native agent |
| Free chat typed by the human. MMH may prefix the text with a timestamp for the harness. The MMH timeline shows the original body and its own message time. | **MMH human message** | — |
| An MMH message carrying peer messages, structured replies, schedules, watcher and shell notices, lifecycle notes, context blocks (memory recall, skill recall, startup guidelines, and attachment notices), or reply-visibility corrections. Its text begins with `<system_note>`, then a line identifying the message and sender, and ends with `</system_note>`. Every harness receives both MMH message kinds in the user role. A compaction summary belongs to the harness that manages that context. See [Message Format](../../../agent/messages/docs/message-format.md#system-note-envelope). | **MMH system note** | — |

Other meanings of the same English words keep their standard names:

- A node in a data structure (an AST, a graph, a tree, a LangGraph graph, a pytest item, an
  accessibility tree) is not a host and keeps the name "node".
- A state machine, machine-readable output and the standard library's `platform.machine()`
  (the CPU architecture) are not hosts.
- A third-party or standard-library API keeps its own parameter names, such as
  `uvicorn.run(host=...)`. Meiva's own names for the same value say `address`.
- The operating system's hostname is a hostname. A host's name in the cluster roster is its
  **host name** (`host_name`).

In code, the replacements follow the words: this host is `this_host` (never `local_host`, which
reads as localhost), a host's name is `host_name`, its id is `host_id`, another host is `peer`,
and a host taken as a target, signer, sender or source is `target_host`, `signer_host`,
`sender_host` or `source_host`.

## Agent stack and deployment

A harness runs turns. It takes input, calls its model and tools, and produces output.
The Meiva Meta-Harness (MMH) makes that loop a persistent, addressable Meiva agent
that can cooperate with other agents.

The [adapter contract](../../../base/lm/harness/docs/harness.md) is the narrow waist.
`connect(resume)` binds the session. MMH passes down only input via `send(text)`
(with any attached image blocks), `interrupt()`, and `close()`. The harness
passes up only its `stream()` of events, including output text, tool steps, usage,
and turn end. The contract's nine invariants govern delivery and session behavior.

MMH owns six duties:

1. **Identity.** UUID, alias, label, `agent.db`, `agents_meta.harness`, harness
   epochs, fork rules, and the launchability birth gate. A restart that switches
   harness opens a new epoch with a separate conversation.
2. **Input.** The inbox renders as exactly two message kinds, human message and
   system note, both delivered with the user role. MMH owns mid-turn steering,
   attachments and images, slash-skill expansion, handoff and continuation context,
   and the delivery ledger and reconciliation that establish which inputs landed.
3. **Capabilities.** MMH supplies `meiva.*` through `execute_code` in the Meiva
   Harness (MH) and through MCP or the CLI in external harnesses. It converges
   MMH skills into each harness's skills directory and provides memory,
   subagents through `spawn_agent`, and schedules.
4. **Output routing.** MMH extracts the public reply in naive or prefix mode,
   applies the reply-visibility correction, and routes `display_to_user`, `ask`,
   and `send_message` through the outbox and cross-host delivery.
5. **Lifecycle.** MMH wakes agents for inbox work by claiming input before running
   a turn, keeps resident sessions with an idle TTL, and prepares credentials,
   environment, and PATH. Interrupt targets only the current turn's foreground
   work. A smooth stop drains, checkpoints, and sends a continuation note. A
   fault retires the session. Close waits for the process tree to exit.
6. **Records.** MMH reads each external harness's timeline from its CLI record
   file and MH's timeline from its native checkpoints. It records work steps
   and per-turn usage and cost, and maps harness-internal background work,
   subagents, and schedules for display.

The harness keeps its model calls, its own tools, its context management
(including MH compaction), and its own subagents and schedules. Whatever MMH
injects into a harness belongs to MMH.

MMH is a layer of the agent stack. Each host runs `agent_host` (the host runtime, or
`host_runtime`) to implement MMH and expose its SDK and MCP surfaces. **Host** names the
deployment and topology unit, the machine and its `~/.meiva/host` home.

MH runs the `agent/` loop with `execute_code`. It runs under MMH alongside
the external harnesses `claude_code`, `codex`, and `antigravity`. MMH operates independently
of MH. In [Station 3](../../decisions/2026-12-17-five-station-post-pg-architecture.md#station-3-harness-protocol-and-capability-unification),
MH's private transcripts move from the MMH `agent.db` into `meiva_harness.db`. MH remains a
supported harness and continues on the Station 3 plan.

Use **MMH** and **MH** after the first full mention in a document. MMH keeps the existing
`agent_host`, `host_runtime`, SDK, and MCP identifiers. MH code follows the planned
`meiva_harness` rename.

### Layer qualifiers

In Meiva docs and UI, an unqualified **subagent**, **schedule**, **memory**, **background
task**, **session**, **tool**, or **note** belongs to MMH. Qualify a harness-internal concept
by its harness name (for example, "Claude Code subagent"). Use **MMH** explicitly when
comparing layers.

- Antigravity and Claude Code agents communicate through MMH. When they run on different
  hosts, the peer protocol routes their messages between those hosts.
- MMH owns and runs MMH schedules, including an `AgentSchedule` in `agent.db` and a host
  schedule in `host.db`. A harness schedule lives and runs inside its harness.
- An MMH subagent is a full Meiva agent with a UUID, alias, inbox, and a place in the roster,
  sidebar, and Inspector. A harness subagent lives inside one harness session.

## Who renames a retired name

A persisted or wire name changes only in its owning station's rewrite, with no compatibility
shim. The rewrite renames the stored or transmitted spelling and every reader of it in one
change. The stations are those of the
[five-station architecture](../../decisions/2026-12-17-five-station-post-pg-architecture.md).

| Retired name | What it is | Replacement | Owner |
|---|---|---|---|
| `node_entry.py` (`node_entry_script`) | the launchd shim that every host plist runs | `host_entry.py` | Station 1 (S3) |
| `host_node` (`ensure_host_node_column`, `HostNode*`) | agent registry column: the host an agent lives on | `host` | Station 2 |
| `machines` table | `host.db` table of the cluster's hosts | `hosts` | Station 2 |
| `list_machines` | external MCP tool | `list_hosts` | Station 3/5 |
| `machine` in `meiva.agents.spawn(machine=...)` and in roster rows | SDK, HTTP and MCP fields | `host` | Station 3/5 |
| `node_id`, `NodeID`, `NodeStatus*`, `unavailable_nodes`, `incomplete_nodes`, `target_node`, `signer_node`, `source_node`, `sender_node`, `allowed_nodes`, `controller_nodes` | peer, HTTP and status wire fields | `host_id`, `HostStatus*`, `unavailable_hosts`, `incomplete_hosts`, `target_host`, `signer_host`, `source_host`, `sender_host`, `allowed_hosts`, `controller_hosts` | Station 3/5 |
| `agent.sdk.call-node`, `agent.sdk.spawn-node`, `inbox.accept-node` | peer packet actions | `agent.sdk.call-host`, `agent.sdk.spawn-host`, `inbox.accept-host` | Station 3/5 |
| `MEIVA_NODE_*` (`MEIVA_NODE_HOME`, `MEIVA_NODE_GATEWAY_URL`, `MEIVA_NODE_CLIENT_CONFIG`) | process environment | `MEIVA_HOST_*` | Station 3/5 |
| `MEIVA_MACHINE_*`, `--machine-name` | sidecar launch environment and flag | `MEIVA_HOST_*`, `--host-name` | Station 3/5 |
| `node-gateway.token`; "Node gateway" for the host API, its CLI client and the CI check "Node gateway and browser tests" | token file, prose and check name | `host-api.token`; "host API" | Station 3/5 |
| `RuntimeProvenance.NATIVE` (`"native"`) | runtime event provenance for the meiva harness | `"meiva"` | Station 3 |
| `native_checkpoints`, `host_native_admissions`, `host_native_stops` | meiva harness tables in `agent.db` | `meiva_harness_*` | Station 3 |
| `NativeDriver`, `host_native*` modules, `agent/runtime/native/` | the meiva harness driver and loop | `MeivaHarness*`, `meiva_harness` | Station 3 |
| `host.json` keys `node`, `peer.node_key_file`, `deploy.controller_nodes` | host bootstrap keys | `name`, `peer.host_key_file`, `deploy.controller_hosts` | Station 4 |
| `host.json` key `peer.host` | a peer's address | `peer.address` | Station 4 |
| `NodeSchedule`, `node_schedule*`; principal `machine-schedule:<host>` | host-scope schedules and their caller identity | `HostSchedule`, `host_schedule*`; `host-schedule:<host>` | Station 4 |
| telemetry labels `machine` and `machine_name`; event field `target_node` | metrics, logs, dashboards and alert rules | `meiva_host` (the `host` label stays the OS hostname); `target_host` | Station 4 |
| `memory/machines/` | per-host directory of the shared memory pool | `memory/hosts/` | Station 4 |

Every other spelling is an in-code identifier or prose, and anyone who touches the code renames
it, with no owner and no shim:

| Retired | Replacement |
|---|---|
| `local_node` | `this_host` |
| `peer_node`, `peer_nodes` | `peer`, `peers` |
| `node_name`, `machine_name`, `NodeName` (of a host) | `host_name` |
| `node_home` | `host_home` |
| `NodeConfig`, `node_config`, `node_cfg`, `node_bootstrap` | `HostConfig`, `host_config`, `host_bootstrap` |
| `node_database`, `node_db`, `node_transaction` | `host_db`, `host_transaction` |
| `node_key`, `node_token` | `host_key`, `host_token` |
| `node_host_client` (`require_node_host_client`) | `host_client` |
| `node_client`, `node_operation`, `node_send`, `node_chat`, `node_sessions`, `node_roster`, `node_outbox`, `node_caller`, `node_role` | the same names with `host` |
| `node_deploy`, `NodeDeployer` | `host_deploy`, `HostDeployer` |
| `retired_node`, `stale_node`, `resolved_node`, `provisioned_node`, `known_by_node`, `UnknownNodeError`, `RevokedNodeError` | the same names with `host` |
| `machine`, `Machine*`, `MACHINE*`, including the package `base/cluster/machine/` | `host`, `Host*`, `HOST*` |
| `native_turn`, `NativeTurn`, `native_harness` (`require_native_harness`) | `meiva_harness_turn`, `MeivaHarnessTurn`, `meiva_harness` |
| "native agent" | "meiva harness agent"; "hosted agent" where it means any agent a host supervises |

A name in the second table that mirrors a persisted or wire name in the first, such as a
variable that holds the `host_node` column, follows that name's owner.

## The vocabulary lint

`scripts/lint/ratchets/vocabulary.py` (the `lint-vocabulary` hook, manual stage, run by CI)
counts the retired names in non-test Python against the per-term totals in
`scripts/lint/baseline/vocabulary.json`. A term matches in every case style and separator:
`local_node`, `LocalNode`, `LOCAL_NODE`, `local-node` and "local nodes" are one term.

- The lint fails only when a term's total rises. Use the word from this page instead.
- A rename or a deletion lowers a count and passes without touching the baseline;
  `.venv/bin/python scripts/lint/ratchets/vocabulary.py --write-baseline` tightens the cap when
  you want to.
- A use may move between files, as in a module split.

The lint owns the exact term list and the few paths where a term's words mean something else,
such as a LangGraph node's name or a pytest node id. It does not read Markdown or TypeScript;
new prose and frontend code use these words anyway.
