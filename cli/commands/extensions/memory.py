from __future__ import annotations

import sys

from base.cluster.machine import MachineIdentityReader
from base.toolchain.git.memory_repo import MemoryBranchMismatch, MemoryRemoteMissing
from meiva_builtins.features.memory.setup import MemoryInitFacts, scaffold


# meiva:note
# Explicitly initialize the memory pool and its template.
#
# Memory repository branch validation belongs to this operator-requested provisioning path,
# never to converge or service startup.
def cmd_memory_init(*, machine: MachineIdentityReader, facts: MemoryInitFacts) -> int:
    print("initializing memory resources...")
    print("  · meiva_memory")
    try:
        scaffold(machine=machine, facts=facts)
    except (MemoryBranchMismatch, MemoryRemoteMissing) as exc:
        print(f"  ✗ {exc}", file=sys.stderr)
        return 1
    print("scaffolded: meiva_memory")
    return 0
