# Machine Identity & Capabilities

## What it is

Two labels define a host in a multi-machine deployment, both resolved by
`base.cluster.machine`:

- **`MachineIdentityReader.name()`** — the stable identifier. The memory git branch
  (`machine-<name>`), `agents_meta.machine`, and the `machines` table PK all read
  from it. Deliberately **not** `socket.gethostname()`, which drifts on macOS
  when switching wifi.
- **`MachineIdentityReader.role()`** — a **frozenset** of capabilities, not a single role.
  Test the required capability with membership in this owner's set.

Source for both: the composition root's `GeneralSettings` (or, until its last root moves, its
`ConfigBoot`; the CLI's source is the `node` of the host's `host.json`, `cli/database/host_node.py`), supplied by `base.cluster.machine.configured.ConfiguredMachineIdentity(source)`, else fail loud
(`MachineNameMissing` / `MachineRoleMissing`); there is no second channel. The role comes from three
*independent* booleans — `MEIVA_MACHINE_SERVE_GATEWAY` /
`MEIVA_MACHINE_SERVE_AGENT_RUNNER` / `MEIVA_MACHINE_SERVE_OBSERVABILITY_STATION` —
so a single box is not a third role, just the relevant flags true.

There is **no TTY prompt**: a missing value fails loud with `MachineNameMissing` /
`MachineRoleMissing`. An agent calling `meiva` has no TTY and would hang on a prompt.

## The capabilities

`ConfiguredMachineIdentity(source)` wraps a composition root's `GeneralSettings` (any
`MachineFields`) or `ConfigBoot` and lazily reads name, capabilities, reachable host, and
description. Construction performs no configuration reads; a `ConfigBoot` source is prepared only at
the first field read. The value module (`base.cluster.machine.identity`) is settings-free; the
configured owner states the fields it reads as a Protocol, so importing a machine or pipeline type
does not build the settings models.
Each field has its own cache; resolving capabilities does not require a machine
name, and an absent description is cached too. `reset()` invalidates only that
owner, so a configuration repair can take effect without touching another
process context. `roles_from_flags` owns capability validation for configuration flag reads,
and `roles_from_input` validates explicit overrides in `set(role=...)`.

`MachineFacts.of(name=, role=, host=, description=)` freezes declared facts. It copies
capability iterables and rejects unknown nonempty tokens immediately; an explicitly empty name
or capability set remains a missing fact, whose corresponding read raises `MachineNameMissing`
or `MachineRoleMissing`. Disabled consumers therefore need not read an unrelated missing role.
`replaced(...)` derives another frozen value without changing the original. Neither value has
`set` or `reset`.

`MachineFacts.capture(owner, ...)` is an explicit snapshot operation on a reader owner. It reads
unreplaced fields once, preserves only the two documented Missing states, and propagates invalid
roles and other read failures. Overrides are selected before reads, so an overridden invalid
field is not fetched. A later owner repair/reset cannot change the captured value.

`MachineIdentityReader` is the shared read-only contract of `MachineFacts` and the `ConfiguredMachineIdentity`
owner. The configured owner and its cache/set/reset behavior remain for live command
repair; `CommandRuntime.machine` and `OwnedBoot.machine` retain that concrete mutation-capable type. Read-only consumers
accept the shared contract, without treating a reader owner as a frozen value.

`MeivaContext.machine` carries the exact root-owned identity. SDK machine reads use
`meiva.context.require_machine()` and reject an absent context or a partial context
without a machine. An explicit context may carry a machine without an agent;
reading its name/description constructs no features, database or execution state.
Graph turns borrow the host's owner. The execution child reconstructs its own
owner from its delivered configuration, rather than serializing live caches.

An independent external attachment captures configuration once and owns a fresh
machine; a borrowed attachment uses the prior context's exact owner. Lease
validation happens before binding, and detach restores the prior context without
resetting its caches. Each CLI invocation owns a fresh command identity; a
successful configuration repair resets that command's owner before the start
identity check. Durable names and cluster role tokens remain unchanged.

| Capability | Owns | Data plane it uses |
|---|---|---|
| `gateway` | the HTTP gateway + this cluster's Postgres / Redis + the gateway-side daemons | its own local instances |
| `agent-runner` | the agent host + the ops server | its own local instances when the host is also `gateway`; otherwise a gateway node's, via `MEIVA_DB_URL` / `MEIVA_REDIS_URL` in its `.env` |
| `observability-station` | the native LGTM observability backends (Loki / Prometheus / Grafana) — the declarative form of the `$MEIVA_HOME/lgtm-host` marker | none of its own — native processes on this host; Grafana dials Loki / Prometheus / Postgres over the host loopback |

A host runs the **union** of its capabilities' services — the per-service
capability declaration is `ServiceSpec.capabilities` in `services/supervision/roster/spec.py`, and the
resulting roster is documented in [Background services](../../../../services/docs/services.md). A **single box**
(`gateway,agent-runner`) is therefore not a special case in the code, just the
host with several non-empty capability sets and the loopback reachable address.

**Only one gateway per cluster.** The labeler / heartbeat / report /
memory-indexer daemons would race on the same DB rows if two ran, and one
frontend is sufficient.

## The `machines` table

Moved to [The machines table](machines-table.md) — the roster row, its addressed
`gateway_url`, the maintenance window a stop can declare, and the spawn-target
invariant.
## Notes

- Any endpoint returning or fanning out per-machine data must declare its
  role scope; the classification rule is in
  `docs/conventions/python-conventions.md`.
- `gateway_auth_headers(access)` presents `gateway_bearer(access)`: this process's delivered machine
  API token (`MEIVA_API_TOKEN`), else the human secret of an operator or gateway-profile
  process; a process launched with the agent or runner profile, a set secret and no token raises
  `GatewayApiTokenMissing` (a remote-managed plane delivers none, so it is exempt);
  empty when open.

## Key Dependencies

- [Background services](../../../../services/docs/services.md) — which services each capability contributes
- [`$MEIVA_HOME` Layout](../../../paths/docs/paths.md) — where the home's `.env` lives
- [CLI](../../../../cli/docs/cli.md) — the `meiva` operator commands

Gateway access is a value, `GatewayAccess(gateway_url, cluster_secret, remote_plane, machine_token,
launcher_profile, gateway_home)`, built by a root from its configuration and its launch facts
(`base/cluster/machine/boot.py`: `gateway_access_from_environment(env, home=...)` from a booted
environment).
`gateway_api_base(gateway_url)`, `gateway_bearer(access)` (in the strict `gateway_access.py`: a pure
function of the value, token first), `gateway_auth_headers(access)` and
`accepted_digests(access, *, home, unit, generation)` read neither settings nor the environment: the
last decides from the digests its daemon read for it — the shell that reads them is
`base/host/db_authority/admission.py:admission_inputs`.
