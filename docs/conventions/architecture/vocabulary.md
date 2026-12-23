# Cluster and liveness vocabulary

One concept has one word. This page is the single source for the words that name the
Meiva agent stack, the machines of a cluster, the processes on them, and agent liveness
and descendant trees. It maps retired names to their replacements and the owners who
rename them, and explains the lint that keeps retired names from growing.
[Why these words](../../decisions/runtime/hosts/2026-12-18-cluster-machine-is-a-host.md).

## The words

| Concept | Word | Retired |
|---|---|---|
| One deployed single-machine instance of MMH, with its `~/.meiva/host/` home, `host.json` and `host.db` | **Host** | node, machine |
| The process that serves a host's API on `:8280` | **`agent_host`**, or "the host runtime"; only where it must be told apart from the host | — |
| The small positive number people use to name an Agent | **alias** | number, agent number, short id |
| The alias table every host holds whole | **fleet aliases**; a host **claims** one with all hosts | registry, directory, gateway |
| Another host, seen from this one | **Peer**, relative to the observing Host | peer node, remote machine |
| A network address: an IP, DNS or tailnet name, with or without a port | **address** or **endpoint** | host |
| Node.js | **node** (`node_bin`, `node_modules`) | — |
| A process or app that runs directly on the operating system | **native** | — |
| The orchestration, event projection, scheduling, and API layer above every harness | **Meiva Meta Harness (MMH)** | — |
| The operations and snapshots of a single Host | **Host Local API** | — |
| The optional MMH layer that connects Hosts | **Fleet** (`meiva_meta_harness/fleet/`) | — |
| The four kinds of cross-Host operation, named by the function in `fleet/ask.py` | **owner** (`ask_owner`), **gather** (`ask_all`), **any** (`ask_any`), **all required** (`require_all`); see the [Fleet contract](../../../meiva_meta_harness/fleet/README.md#the-four-kinds-of-cross-host-operation) | broadcast, fan-out |
| The program that runs one agent's loop | **harness** | — |
| The built-in agent CLI (`harness="meiva"`) and a peer of Claude Code, Codex, and Antigravity | **Meiva Harness (MH)** (`MeivaHarness*`, `meiva_harness_*`) | native |
| The shared command and event contract for Meiva Harness, Claude Code, Codex, and Antigravity | **Agent Runtime Protocol (ARP)** | — |
| An agent whose harness process a host supervises | **hosted agent** | native agent |
| Free chat typed by the human. MMH may prefix the text with a timestamp for the harness. The MMH timeline shows the original body and its own message time. | **MMH human message** | — |
| An MMH message carrying peer messages, structured replies, schedules, lifecycle notes, or MMH platform context blocks. Its text begins with `<system_note>`, then a line identifying the message and sender, and ends with `</system_note>`. Every harness receives both MMH message kinds in the user role. Background shell/watcher completions use `<background-task-notification>`; MH-internal attachments, compaction summaries, reminders, and notices use `<attachment>`, `<context-summary>`, `<harness-reminder>`, and `<harness-notice>`. See [Message Format](../../../meiva_harness/agent/messages/docs/message-format.md#system-note-envelope). | **MMH system note** | — |
| The human owner acting through the Meiva web UI, the `meiva` CLI or an SDK, and the HTTP, relay and CLI surfaces that act for them | **user** (`User*`, `user_*`, `USER_*`, `user:<cluster>`) | operator (`Operator*`, `operator_*`, `OPERATOR_*`, `operator:<cluster>`) |

Other meanings of the same English words keep their standard names:

- A node in a data structure (an AST, a graph, a tree, a LangGraph graph, a pytest item, an
  accessibility tree) is not a host and keeps the name "node".
- A state machine, machine-readable output and the standard library's `platform.machine()`
  (the CPU architecture) are not hosts.
- A third-party or standard-library API keeps its own parameter names, such as
  `uvicorn.run(host=...)`. Meiva's own names for the same value say `address`.
- The operating system's hostname is a hostname. A host's name in the cluster roster is its
  **host name** (`host_name`).
- The Python standard library's `operator` module, AST `operator` nodes, shell, SQL, regex and search operators, LaTeX `\operatorname`, the Pyright diagnostic `reportOperatorIssue` and the TypeScript-ESLint rule name keep their names; the vocabulary lint's baseline holds the remaining legitimate uses.

In code, the replacements follow the words: this host is `this_host` (never `local_host`, which
reads as localhost), a host's name is `host_name`, its id is `host_id`, another host is `peer`,
and a host taken as a target, signer, sender or source is `target_host`, `signer_host`,
`sender_host` or `source_host`.

## Agent stack and deployment

A harness runs turns. It takes input, calls its model and tools, and produces output.
The Meiva Meta Harness (MMH) makes that loop a persistent, addressable Meiva agent
that can cooperate with other agents.

The [adapter contract](../../../base/lm/harness/docs/harness.md) is the narrow waist.
`connect(resume)` binds the session. MMH passes down only input via `send(text)`
(with any attached image blocks), `interrupt()`, and `close()`. The harness
passes up only its `stream()` of events, including output text, tool steps, usage,
and turn end. The contract's nine invariants govern delivery and session behavior.

MMH owns six duties:

1. **Identity.** UUID, alias, label, `agent.db`, `agents_meta.harness`, harness
   epochs, and the launchability birth gate. A restart that switches
   harness opens a new epoch with a separate conversation.
2. **Input.** The inbox renders as exactly two message kinds, human message and
   system note, both delivered with the user role. MMH owns mid-turn steering,
   attachments and images, slash-skill expansion, handoff and continuation context,
   and the delivery ledger and reconciliation that establish which inputs landed.
3. **Capabilities.** MMH supplies `meiva.*` through `execute_code` in the Meiva
   Harness (MH) and through MCP or the CLI in external harnesses. It converges
   MMH skills into each harness's skills directory and provides memory,
   subagents through `spawn_agent`, and schedules.
4. **Output routing.** MMH extracts the public reply in naive or prefix mode
   and applies the reply-visibility correction. `display_to_user` and `ask` are
   written to the agent's own database on its Host; `send_message` goes through
   a direct call to the target's Host.
5. **Lifecycle.** MMH wakes agents for inbox work by claiming input before running
   a turn, keeps resident sessions with an idle TTL, and prepares credentials,
   environment, and PATH. Interrupt targets only the current turn's foreground
   work. A smooth stop drains, checkpoints, and sends a continuation note. A
   fault retires the session. Close waits for the process tree to exit.
6. **Records.** MMH reads each external harness's timeline from its CLI record
   file and MH's timeline from its Meiva Harness checkpoints. It records work steps
   and per-turn usage and cost, and maps harness-internal background work,
   subagents, and schedules for display.

The harness keeps its model calls, its own tools, its context management
(including MH compaction), and its own subagents and schedules. Whatever MMH
injects into a harness belongs to MMH.

Each **Host** is a deployed single-machine instance of MMH at `~/.meiva/host/`.
It serves the Host Local API and supports its browser, CLI, SDK and MCP clients with
zero peers. Fleet uses this API for enrollment and authentication, live read
fan-out, point-to-point writes, global aliases, release orchestration and
shared-account probe scheduling. The
[Host and Fleet contract](../../../meiva_meta_harness/fleet/README.md) defines
partial reads and the at-least-once, at-most-once and effectively-once guarantees.

MH runs the `meiva_harness/agent/` loop with `execute_code`. It runs under MMH alongside
the external harnesses `claude_code`, `codex`, and `antigravity`. MMH operates independently
of MH. The [target separation](design-principles.md) places MMH in `meiva_meta_harness/` at
`~/.meiva/host/` and MH in `meiva_harness/` at `~/.meiva/harness/`.
In [Station 3](../../decisions/2026-12-17-five-station-post-pg-architecture.md#station-3-harness-protocol-and-capability-unification),
MH's private transcripts move from the MMH `agent.db` into `meiva_harness.db`. MH remains a
supported harness and continues on the Station 3 plan.

Use **MMH** and **MH** after the first full mention in a document. MMH keeps the existing
`agent_host`, `host_runtime`, SDK, and MCP identifiers. MH code uses the `meiva_harness` names.

### Layer qualifiers

In Meiva docs and UI, an unqualified **descendant**, **schedule**, **memory**, **background
task**, **session**, **tool**, or **note** belongs to MMH. Qualify a harness-internal concept
by its harness name (for example, "Claude Code descendant" or "Claude Code `Agent` tool").
Use **MMH** explicitly when comparing layers.

- Antigravity and Claude Code agents communicate through MMH. When they run on different
  hosts, the peer protocol routes their messages between those hosts.
- MMH owns and runs MMH schedules, including an `AgentSchedule` in `agent.db` and a host
  schedule in `host.db`. A harness schedule lives and runs inside its harness.
- An MMH descendant (created via `spawn_agent`) is a full Meiva agent with a UUID, alias,
  inbox, and a place in the roster, sidebar (when `display_to_user=True`), and Inspector.
  A harness-internal descendant lives inside one harness session and maps into Meiva's
  `descendant` concept at the harness boundary.

A **descendant** is one concept: anyone working below an Agent, at any depth. The two sources
differ only in identity (a Meiva UUID, or the CLI's own id, so a harness-internal one cannot be
opened or messaged) and in how much the CLI lets Meiva see. Records, computation and display are
the same for both. Each entry of a harness's background work, and each listed descendant, carries
`parent_id`: the sub-session that started it, or none for the Agent itself.

## Agent liveness and descendant vocabulary

Agent liveness models orthogonal axes. **Never collapse these axes into a single enum.**

### Orthogonal liveness axes

| Axis | Values / Meaning | Notes |
|---|---|---|
| **Reachability** | `reachable` \| `unavailable` | Whether the host, bridge, or session can currently be observed. `unavailable` is never silently collapsed to `idle`. |
| **Process lifecycle** (`agent.db`) | `running` \| `idling` | Internal OS process and lease ownership per the [2026-08-22 agent status ADR](../../decisions/agents/lifecycle/2026-08-22-agent-status-model.md). This is operational lease state, **not** turn execution or liveness. |
| **Foreground execution** (`working`) | `bool` | Strictly foreground work on this node itself: currently streaming LLM output, streaming a tool call, or executing a foreground tool call. Does **not** include schedules, background commands/tasks, or descendants. |
| **Pending owned work** | live `schedules`, live `background` commands/tasks, `descendants` | Non-foreground work owned by this agent or session that keeps it active while it is not foreground `working`. |

### Summary liveness vocabulary

The canonical summary liveness vocabulary is **`working` | `active` | `idle` | `unavailable`**:

| Word | Definition | Retired |
|---|---|---|
| **`working`** | This node itself is currently streaming LLM output, streaming a tool call, or executing a foreground tool call. | — |
| **`active`** | Transitive / recursive fixed-point across **all** owned work and **all** descendants at **any** depth: `active(a) <=> working(a) OR schedules(a) > 0 OR shells(a) > 0 OR background(a) OR exists d in descendants(a): active(d)`. Covers visible child Meiva agents (`display_to_user=True`), hidden Meiva workers (`display_to_user=False`), and harness-internal descendants across arbitrary depth (children, grandchildren, great-grandchildren, ...). | — |
| **`idle`** | `reachable(a) AND NOT active(a)`: reachable, not foreground `working`, and holding no live schedule, background task, or active descendant. | `idling` (for summary liveness; `idling` remains a process-lease status in `agent.db`), `online` (dead summary state) |
| **`unavailable`** | Host, bridge, or session cannot be observed. Never silently collapsed to `idle`. A Cloud Personal Agent has no Bridge, so it is always `unavailable`; its `last_seen_at` says when it last called Meiva as itself. | — |

Invariants:

- `working => active`
- `active => NOT idle`
- `unavailable` is distinct from `idle` (unobserved state never implies inactivity)

One function decides it: `derive_liveness_graph`
(`base/api_contracts/agent_liveness.py`). The sidebar roster and `get_status`
(SDK, MCP, CLI) both reach it through `user_views/user_roster.py`, over the
Agent's own turns and background work and its descendants on every Host. A
caller reads this answer and does not derive one of its own. The answer states
what is known: a Host that does not answer changes no state, and the roster and
`get_status` name it in `unavailable_hosts`. `unavailable` means that this Agent
itself cannot be observed. `get_status` asks peers only while the Agent is not
known to be busy, under one short deadline.

The timeline page is not a summary: it reports the foreground turn only
(`run_status` and `working`).

### `ancestor` and `descendant` vocabulary

The platform/domain relationship is **`ancestor` ↔ `descendant`** (never single-hop `subagent` / `child`):

| Concept | Word | Notes |
|---|---|---|
| An agent or session that spawned another, directly or transitively | **`ancestor`** | Inverse of `descendant`. |
| An agent or harness-internal worker spawned under an ancestor at any depth | **`descendant`** | Replaces single-hop `subagent` / `child` for platform and domain concepts. |
| All active descendants of `a` across all depths (both visible and hidden) | **`active_descendants`** | Domain truth used to compute `active(a)`. |
| Active descendants of `a` hidden from the sidebar (`display_to_user=False` Meiva workers and harness-internal descendants), stopping at visible child boundaries | **`active_hidden_descendants`** | UI visibility projection only; see below. |
| An external provider's raw tool/event | provider-qualified **`subagent`** | Use `subagent` **only** when naming an external provider's raw tool or event (for example, Antigravity `invoke_subagent`, Claude Code `Agent` tool, Codex `spawnAgent`), which maps into Meiva's `descendant` concept at the harness boundary. |

### Parent: birth record and the user's nesting

An Agent's **parent** is who is above it now. It comes from two records: the Agent
that created it (`parent` in its registry row, fixed at birth) and the Agent the
user **nested** it under (`nested_under`, in the same row on the Agent's own Host,
set and taken off from the sidebar). The effective parent is derived only by
`effective_parents` (`host_runtime/user_views/lineage.py`): the nesting if there is
one, else the birth record. A Host checks only that an Agent is not nested under
itself, so writes on two Hosts can close a cycle; every nesting on a cycle is
ignored until one of them is taken off.

A nesting changes where the Agent is in the tree, whose busy state and counts it
is part of, and `ancestor` / `descendant` in that sense. It does not change memory
inheritance (the birth chain), who the Agent sends messages to or who it reports to.

### Domain truth vs. UI visibility projection

Keep domain truth and UI visibility projection strictly separate:

- **Domain truth**: `active(a)` and `active_descendants` include **all** active descendants at any depth — both `display_to_user=True` visible child Meiva agents and `display_to_user=False` hidden Meiva workers / harness-internal descendants.
- **UI visibility projection**: Whether a descendant is `visible` (`display_to_user=True`, already rendered as its own row in the sidebar) or `hidden` (`display_to_user=False`, including hidden Meiva workers and all harness-internal descendants) is an orthogonal presentation concern. In the roster a Meiva descendant is visible when it was born shown or has since been shown, by the user or by a new message or question for them (`on_user_roster` in `chat_view.py`).
- **Sidebar badge rule**: Visible descendants are excluded from an ancestor's sidebar hidden-descendant badge (`active_hidden_descendants`), and counting stops at visible child boundaries because visible children render their own rows and badges (users never do mental subtraction).
- **Working ring rule**: `WorkingRing` everywhere (Timeline, Sidebar, Inspector) strictly means **`working`** (foreground execution). `active && !working` does not spin the ring; it renders via schedule/background/descendant indicators and the `Active` state label.
- **Subtree counts**: a row's shell, schedule and descendant counts cover itself and every hidden descendant below it, stopping at a descendant that has a row of its own.
- **Provider observability boundaries** differ by CLI. See [background work](../../../base/lm/harness/docs/background-work.md#observability-boundaries).

## Who renames a retired name

A persisted or wire name changes only in its owning station's rewrite, with no compatibility
shim. The rewrite renames the stored or transmitted spelling and every reader of it in one
change. The stations are those of the
[five-station architecture](../../decisions/2026-12-17-five-station-post-pg-architecture.md).

| Retired name | What it is | Replacement | Owner |
|---|---|---|---|
| `node_entry.py` (`node_entry_script`) | the launchd shim that every host plist runs | `host_entry.py` | Station 1 (S3) |
| `machines` table | `host.db` table of the cluster's hosts | `hosts` | Station 2 |
| `list_machines` | external MCP tool | `list_hosts` | Station 3/5 |
| `machine` in `meiva.agents.spawn(machine=...)` and in roster rows | SDK, HTTP and MCP fields | `host` | Station 3/5 |
| `node_id`, `NodeID`, `NodeStatus*`, `unavailable_nodes`, `incomplete_nodes`, `target_node`, `signer_node`, `source_node`, `sender_node`, `allowed_nodes`, `controller_nodes` | peer, HTTP and status wire fields | `host_id`, `HostStatus*`, `unavailable_hosts`, `incomplete_hosts`, `target_host`, `signer_host`, `source_host`, `sender_host`, `allowed_hosts`, `controller_hosts` | Station 3/5 |
| `agent.sdk.call-node`, `agent.sdk.spawn-node`, `inbox.accept-node` | peer packet actions | `agent.sdk.call-host`, `agent.sdk.spawn-host`, `inbox.accept-host` | Station 3/5 |
| `MEIVA_NODE_*` (`MEIVA_NODE_HOME`, `MEIVA_NODE_GATEWAY_URL`) | process environment | `MEIVA_HOST_*` | Station 3/5 |
| `MEIVA_MACHINE_*`, `--machine-name` | sidecar launch environment and flag | `MEIVA_HOST_*`, `--host-name` | Station 3/5 |
| `node-gateway.token`, `host-local.token`, `cluster-peer.token`; "Node gateway" for the host API, its CLI client and the CI check "Node gateway and browser tests" | token file, prose and check name | `<host_home>/meiva.token`; "host API" | Station 3/5 |
| `RuntimeProvenance.NATIVE` (`"native"`) | runtime event provenance for the meiva harness | `"meiva"` | Station 3 |
| `native_checkpoints`, `host_native_admissions`, `host_native_stops` | meiva harness tables in `agent.db` | `meiva_harness_*` | Station 3 |
| `NativeDriver`, `host_native*` modules, `meiva_harness/agent/runtime/native/` | the meiva harness driver and loop | `MeivaHarness*`, `meiva_harness` | Station 3 |
| `host.json` key `node` | host bootstrap key | `name` | Station 4 |
| `host.json` key `peer.host` | a peer's address | `peer.address` | Station 4 |
| `NodeSchedule`, `node_schedule*`; principal `machine-schedule:<host>` | host-scope schedules and their caller identity | `HostSchedule`, `host_schedule*`; `host-schedule:<host>` | Station 4 |
| telemetry labels `machine` and `machine_name`; event field `target_node` | metrics, logs, dashboards and alert rules | `meiva_host` (the `host` label stays the OS hostname); `target_host` | Station 4 |
| `memory/machines/` | per-host directory of the shared memory pool | `memory/hosts/` | Station 4 |
| `operator_attention_spans`, `operator_agent_label`, `operator_chat_visibility`, `operator_chat_visibility_receipts`; principal `operator:<cluster>`; `input_source` `"operator"`; `/host-local/operator-*` routes; `operator-scoped`, `operator-live-agents`; `operator_*` capability keys (`operator_commands` becomes `user_slash_commands`) | stored tables, principal, input source and wire/route names | `user_*` table names, principal `user:<cluster>`, `input_source` `"user"`, `/host-local/user-*`, `user-scoped`, `user-live-agents`, `user_*` capability keys | 2026-12-20 operator to user rename |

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
| `node_token` | `host_token` |
| `node_host_client` (`require_node_host_client`) | `host_client` |
| `node_client`, `node_operation`, `node_send`, `node_chat`, `node_sessions`, `node_roster`, `node_outbox`, `node_caller`, `node_role` | the same names with `host` |
| `node_deploy` | `host_deploy` |
| `retired_node`, `stale_node`, `resolved_node`, `provisioned_node`, `known_by_node`, `UnknownNodeError`, `RevokedNodeError` | the same names with `host` |
| `machine`, `Machine*`, `MACHINE*`, including the package `base/cluster/machine/` | `host`, `Host*`, `HOST*` |
| `native_turn`, `NativeTurn`, `native_harness` (`require_native_harness`) | `meiva_harness_turn`, `MeivaHarnessTurn`, `meiva_harness` |
| "native agent" | "meiva harness agent"; "hosted agent" where it means any agent a host supervises |
| `operator`, `Operator*`, `operator_*`, `OPERATOR_*` | `user`, `User*`, `user_*`, `USER_*` |

A name in the second table that mirrors a persisted or wire name in the first, such as a
variable that holds rows of the `machines` table, follows that name's owner.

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

`operator` is retired too; its baseline counts only the legitimate non-human uses that remain (such as the Python standard library's `operator` module).

The lint owns the exact term list and the few paths where a term's words mean something else,
such as a LangGraph node's name or a pytest node id. It does not read Markdown or TypeScript;
new prose and frontend code use these words anyway.
