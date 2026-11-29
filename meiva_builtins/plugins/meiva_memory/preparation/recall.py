# meiva:link meiva_builtins/plugins/meiva_memory/docs/meiva_memory.md

from collections.abc import Set


def recall_exclusions(paths: Set[str], window: int, compact_version: int) -> frozenset[str]:
    return frozenset() if compact_version > window else frozenset(paths)


def recall_delta(window: int, compact_version: int, recalled: Set[str] | None) -> Set[str] | None:
    if recalled is not None:
        return recalled
    return frozenset() if compact_version > window else None
