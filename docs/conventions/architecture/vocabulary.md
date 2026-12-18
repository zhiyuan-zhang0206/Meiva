# Cluster vocabulary

One concept has one word. This page is the single source for the words that name the
machines of a Meiva cluster and the processes on them. It maps every retired name to its
replacement and to the owner who renames it, and it explains the lint that keeps retired names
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
| The harness Meiva implements itself (harness `meiva`) | **meiva harness** (`MeivaHarness*`, `meiva_harness_*`) | native |
| An agent whose harness process a host supervises | **hosted agent** | native agent |

These words are about the cluster. Other meanings of the same English words keep their
standard names:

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
| `machine`, `Machine*`, `MACHINE*`, including the packages `base/cluster/machine/` and `base/telemetry/machine/` | `host`, `Host*`, `HOST*` |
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
