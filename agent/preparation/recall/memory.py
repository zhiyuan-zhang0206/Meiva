# meiva:link meiva_builtins/plugins/meiva_memory/docs/meiva_memory.md

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass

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


@dataclass(frozen=True, slots=True)
class MemoryRecallRequest:
    query: str
    limit: int
    deadline: float
    threshold: float
    exclude: tuple[str, ...]


def memory_request(
    query: str,
    settings: MemoryRecall,
    *,
    excluded: Collection[str],
    isolated: bool,
) -> MemoryRecallRequest | None:
    if isolated or not settings.passive_memory_recall_enabled or not query:
        return None
    if settings.memory_recall_inject_max == 0:
        return None
    return MemoryRecallRequest(
        query,
        settings.memory_recall_inject_max,
        settings.memory_recall_deadline_seconds,
        settings.memory_recall_inject_threshold,
        tuple(sorted(set(excluded))),
    )
