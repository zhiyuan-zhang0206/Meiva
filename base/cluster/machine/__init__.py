# meiva:note
# Explicitly owned machine identity and cluster capability values.
#
# Composition roots construct `ConfiguredMachineIdentity(general)` (a `GeneralSettings`) in
# `base.cluster.machine.configured` without reading any fields at construction.
# Each owner caches its own name, capabilities, reachable host and optional
# description; resetting one owner never changes another. Read-only consumers take
# `MachineIdentityReader`, which both `ConfiguredMachineIdentity` and
# `MachineFacts` satisfy. SDK consumers use the machine in their `MeivaContext`.
#
# Machine names are stable deployment labels, never inferred from hostnames.
# Capabilities are independently declared gateway, agent-runner and
# observability-station flags; a host runs their union. Missing name/role and
# invalid capability tokens retain their explicit errors. The gateway URL helper is
# independent of identity.
# meiva:link base/cluster/machine/docs/machine.md

from base.cluster.machine.gateway_access import (
    GatewayApiBaseMissing,
    gateway_api_base,
)
from base.cluster.machine.identity import (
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
