from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path

from base.cluster.machine import MachineIdentityReader
from base.toolchain.git.memory_repo import MemoryBranchMismatch, MemoryRemoteMissing
from meiva_builtins.features.memory.setup import MemoryInitFacts, scaffold

_TRUE = frozenset({"1", "true", "yes", "on"})
_FALSE = frozenset({"", "0", "false", "no", "off"})


def _flag(environ: Mapping[str, str], name: str) -> bool:
    value = environ.get(name, "").strip().lower()
    if value in _TRUE:
        return True
    if value in _FALSE:
        return False
    raise ValueError(f"{name} must be a boolean (true/false), got {environ[name]!r}")


# meiva:note
# The values the memory scaffold provisions from, read once from the command's environment (the
# process environment with the home's `.env` loaded) and its home: the two memory provisioning
# settings, `MEIVA_MEMORY_KEEP_LOCAL` and `MEIVA_MEMORY_REMOTE`.
def scaffold_facts(environ: Mapping[str, str], *, home: Path) -> MemoryInitFacts:
    return MemoryInitFacts(
        home=home,
        memory_keep_local=_flag(environ, "MEIVA_MEMORY_KEEP_LOCAL"),
        memory_remote=environ.get("MEIVA_MEMORY_REMOTE", ""),
    )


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
