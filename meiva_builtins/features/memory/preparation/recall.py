# meiva:link meiva_builtins/features/memory/docs/meiva_memory.md

from collections.abc import Mapping, Set


def recall_exclusions(paths: Set[str], window: int, compact_version: int) -> frozenset[str]:
    return frozenset() if compact_version > window else frozenset(paths)


def recall_context_blocks(
    blocks: Mapping[str, str], window: int, compact_version: int
) -> dict[str, str]:
    return {} if compact_version > window else dict(blocks)


def recall_delta(window: int, compact_version: int, recalled: Set[str] | None) -> Set[str] | None:
    if recalled is not None:
        return recalled
    return frozenset() if compact_version > window else None
