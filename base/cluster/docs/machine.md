# Machine Identity

## What it is

A host is known by its name, resolved by `base.api_contracts.machine_identity`. Every host is a
peer: none carries a role.

- **`MachineIdentityReader.name()`** — the stable identifier. Deliberately **not**
  `socket.gethostname()`, which drifts on macOS when switching wifi.

Source: the host's `host.json` `node`, read by `meiva_meta_harness/cli/database/host_node.py` and
supplied by `base.cluster.configured_machine.ConfiguredMachineIdentity(source)`.

There is **no TTY prompt**: a missing value fails loud with `MachineNameMissing`. An agent calling
`meiva` has no TTY and would hang on a prompt.

## Owners and facts

`ConfiguredMachineIdentity(source)` wraps a composition root's `GeneralSettings` (any
`MachineFields`) or a callable returning one and lazily reads name, reachable host, and
description. Construction performs no reads; a callable source is consulted only at
the first field read. The value module (`base.api_contracts.machine_identity`) is settings-free; the
configured owner states the fields it reads as a Protocol, so importing a machine or pipeline type
does not build the settings models.
Each field has its own cache; reading the host does not require a machine
name, and an absent description is cached too. `reset()` invalidates only that
owner, so a configuration repair can take effect without touching another
process context.

`MachineFacts.of(name=, host=, description=)` freezes declared facts. An explicitly empty name
remains a missing fact, whose read raises `MachineNameMissing`.
`replaced(...)` derives another frozen value without changing the original. Neither value has
`set` or `reset`.

`MachineFacts.capture(owner, ...)` is an explicit snapshot operation on a reader owner. It reads
unreplaced fields once, preserves a missing name, and propagates other read
failures. Overrides are selected before reads, so an overridden field is not fetched. A later owner repair/reset cannot change the captured value.

`MachineIdentityReader` is the shared read-only contract of `MachineFacts` and the `ConfiguredMachineIdentity`
owner. The configured owner and its cache/set/reset behavior remain for live command
repair; `CommandRuntime.host_identity` retains that concrete mutation-capable type. Read-only consumers
accept the shared contract, without treating a reader owner as a frozen value.

`MeivaContext.host_identity` carries the exact root-owned identity. SDK machine reads use
`meiva.context.require_host_identity()` and reject an absent context or a partial context
without a machine. An explicit context may carry a machine without an agent;
reading its name/description constructs no features, database or execution state.
Graph turns borrow the host's owner. The execution child reconstructs its own
owner from its delivered configuration, rather than serializing live caches.

Each CLI invocation owns a fresh command identity; a
successful configuration repair resets that command's owner before the start
identity check. Durable names remain unchanged.

Launchd owns the deployed host and its web and sidecar units;
`host_deploy` renders every unit spec from one table, installs the specs through
`ProcessSupervisor`, copies the release entrypoints, and reloads the installed
units. See
[Background services](../../../meiva_meta_harness/docs/services/services.md).

## Key Dependencies

- [Background services](../../../meiva_meta_harness/docs/services/services.md) — host, web, sidecar and bridge units
- [`$MEIVA_HOME` Layout](../../../base/paths/docs/paths.md) — Meiva home and host home paths
- [CLI](../../../meiva_meta_harness/cli/docs/cli.md) — the `meiva` user commands
