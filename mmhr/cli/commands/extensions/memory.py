from __future__ import annotations

import sys

from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from mmhr.cli.commands.extensions.memory_setup import MemoryInitFacts, scaffold
from mmhr.operations.toolchain.git.memory_repo import (
    MemoryBranchMismatch,
    MemoryRemoteMissing,
)


# meiva:note
# Explicitly initialize the memory pool and its template.
#
# Memory repository branch validation belongs to this user-requested provisioning path,
# never to converge or service startup.
def cmd_memory_init(*, host_identity: MachineIdentityReader, facts: MemoryInitFacts) -> int:
    print("initializing memory resources...")
    print("  · meiva_memory")
    try:
        scaffold(host_identity=host_identity, facts=facts)
    except (MemoryBranchMismatch, MemoryRemoteMissing) as exc:
        print(f"  ✗ {exc}", file=sys.stderr)
        return 1
    print("scaffolded: meiva_memory")
    return 0
