# meiva:link meiva_builtins/features/memory/docs/meiva_memory.md

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from pathlib import PurePosixPath

from base.api_contracts.memory_search import (
    EXCLUDED_MEMORY_BASENAMES,
    MEMORY_CONTEXT_MAX_BLOCKS,
    MEMORY_CONTEXT_MAX_SNIPPET_CHARS,
    MemoryContextBlock,
)
from base.host.env.agent_slices import MemoryRecall

_FRAMING = (
    "Memory notes related to the current conversation, retrieved "
    "automatically, each with the passage that matched and its relevance score. "
    "These point into shared memory at meiva.memory.SHARED_PATH -- read a path in full "
    "when it looks relevant."
)


@dataclass(frozen=True)
class SearchHit:
    path: str
    description: str
    score: float
    chunk: str


def qualifying(
    results: Sequence[SearchHit], *, threshold: float, limit: int, present: Collection[str]
) -> list[SearchHit]:
    picked: list[SearchHit] = []
    for item in sorted(results, key=lambda r: r.score, reverse=True):
        if item.score < threshold or len(picked) >= limit:
            break
        if item.path not in present:
            continue
        picked.append(item)
    return picked


def _render_entry(item: SearchHit) -> str:
    header = f"- {item.path} (score {item.score:.2f})"
    if item.description:
        header += f": {item.description}"
    if not item.chunk or item.chunk == item.description:
        return header
    passage = "\n".join(f"  > {line}" if line else "  >" for line in item.chunk.splitlines())
    return f"{header}\n{passage}"


def render_note_text(picked: Sequence[SearchHit]) -> str:
    return f"{_FRAMING}\n\n" + "\n".join(_render_entry(item) for item in picked)


def window_context_blocks(
    injected_blocks: Mapping[str, str],
) -> tuple[MemoryContextBlock, ...]:
    """Keep the latest bounded non-empty passive-recall blocks, never navigation files."""
    kept: list[MemoryContextBlock] = []
    for path, snippet in injected_blocks.items():
        if not snippet.strip():
            continue
        if PurePosixPath(path).name in EXCLUDED_MEMORY_BASENAMES:
            continue
        kept.append(
            MemoryContextBlock(
                path=path,
                snippet=snippet[:MEMORY_CONTEXT_MAX_SNIPPET_CHARS],
            )
        )
    return tuple(kept[-MEMORY_CONTEXT_MAX_BLOCKS:])


@dataclass(frozen=True, slots=True)
class MemoryRecallRequest:
    query: str
    limit: int
    deadline: float
    threshold: float
    cosine_pregate: float
    exclude: tuple[str, ...]
    context_blocks: tuple[MemoryContextBlock, ...]


def memory_request(
    query: str,
    settings: MemoryRecall,
    *,
    excluded: Collection[str],
    injected_blocks: Mapping[str, str] | None = None,
) -> MemoryRecallRequest | None:
    if not settings.passive_memory_recall_enabled or not query:
        return None
    if settings.memory_recall_inject_max == 0:
        return None
    return MemoryRecallRequest(
        query,
        settings.memory_recall_inject_max,
        settings.memory_recall_deadline_seconds,
        settings.memory_recall_inject_threshold,
        settings.memory_recall_cosine_pregate,
        tuple(sorted(set(excluded))),
        window_context_blocks(injected_blocks or {}),
    )
