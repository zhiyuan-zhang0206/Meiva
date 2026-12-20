# meiva:note
# Explicitly owned machine identity and cluster capability values.
#
# Composition roots construct `ConfiguredMachineIdentity(general)` (a `GeneralSettings`) in
# `base.cluster.configured_machine` without reading any fields at construction.
# Each owner caches its own name, capabilities, reachable host and optional
# description; resetting one owner never changes another. Read-only consumers take
# `MachineIdentityReader`, which both `ConfiguredMachineIdentity` and
# `MachineFacts` satisfy. SDK consumers use the machine in their `MeivaContext`.
#
# Machine names are stable deployment labels, never inferred from hostnames.
# Capabilities are independently declared gateway and agent-runner flags; a host runs their union. Missing name/role and
# invalid capability tokens retain their explicit errors. The gateway URL helper is
# independent of identity.
# meiva:link meiva_meta_harness/cluster/machine/docs/machine.md

from base.api_contracts.machine_identity import (
    MachineFacts,
    MachineIdentityReader,
    MachineNameMissing,
    MachineRole,
    MachineRoleInvalid,
    MachineRoleMissing,
    MachineRoles,
    format_capabilities,
    roles_from_flags,
    validate_machine_name,
)
from meiva_meta_harness.cluster.machine.gateway_access import (
    GatewayApiBaseMissing,
    gateway_api_base,
)

__all__ = [
    "GatewayApiBaseMissing",
    "MachineFacts",
    "MachineIdentityReader",
    "MachineNameMissing",
    "MachineRole",
    "MachineRoleInvalid",
    "MachineRoleMissing",
    "MachineRoles",
    "format_capabilities",
    "gateway_api_base",
    "roles_from_flags",
    "validate_machine_name",
]
