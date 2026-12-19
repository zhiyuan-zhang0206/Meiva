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
(`MachineNameMissing` / `MachineRoleMissing`); there is no second channel. The role comes from two
*independent* booleans — `MEIVA_MACHINE_SERVE_GATEWAY` /
`MEIVA_MACHINE_SERVE_AGENT_RUNNER` —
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

Each CLI invocation owns a fresh command identity; a
successful configuration repair resets that command's owner before the start
identity check. Durable names and cluster role tokens remain unchanged.

| Capability | Current role |
|---|---|
| `gateway` | legacy role label accepted by the machine identity contract; the Agent Host serves the API and browser origin on every host |
| `agent-runner` | the Agent Host and its launchd sidecars; each host keeps its own SQLite state |
| `observability-station` | legacy role label accepted by the machine identity contract; no services |

Launchd owns the deployed host and the installed web and sidecar units;
`host_deploy` renders every unit spec from one table, installs the specs through
`ProcessSupervisor`, copies the release entrypoints, and reloads the installed
units. The capability flags do not select a service roster. See
[Background services](../../../../services/docs/services.md).

## The `machines` table

Moved to [The machines table](machines-table.md) — the roster row, its addressed
`gateway_url`, the maintenance window a stop can declare, and the spawn-target
invariant.
## Notes

- Any endpoint returning or fanning out per-machine data must declare its
  role scope; the classification rule is in
  `docs/conventions/python-conventions.md`.

## Key Dependencies

- [Background services](../../../../services/docs/services.md) — host, web, sidecar and bridge units
- [`$MEIVA_HOME` Layout](../../../paths/docs/paths.md) — where the home's `.env` lives
- [CLI](../../../../cli/docs/cli.md) — the `meiva` operator commands

`gateway_api_base(gateway_url)` (in the strict `gateway_access.py`) is a pure function of the
configured gateway URL and reads neither settings nor the environment.
