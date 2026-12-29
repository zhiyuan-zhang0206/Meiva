# meiva:link meiva_builtins/features/memory/docs/memory-recall.md
from __future__ import annotations

from collections.abc import Mapping, Sequence
from types import MappingProxyType

from base.agents.prompt.recall.query import recall_query
from base.api_contracts.host.capabilities.host_capability_wire import MemoryHit
from base.api_contracts.host.capabilities.memory_search import (
    MEMORY_CONTEXT_MAX_BLOCKS,
    MEMORY_CONTEXT_MAX_SNIPPET_CHARS,
    MemoryContextBlock,
)
from base.host.env.agent_slices import MemoryRecall
from base.log import logger

from ..hosted_memory import HostedMemory
from .recall_breaker import RecallBreaker
from .recall_record import RecallOffer

_FRAMING = (
    "Memory notes related to the current conversation, retrieved "
    "automatically, each with the passage that matched and its relevance score. "
    "These point into shared memory at meiva.memory.SHARED_PATH -- read a path in full "
    "when it looks relevant."
)


async def recall_memory(
    conversation: Sequence[str],
    *,
    memory: HostedMemory,
    settings: MemoryRecall,
    seen: RecallOffer,
    breaker: RecallBreaker,
) -> tuple[str, RecallOffer] | None:
    """The note text listing shared-memory passages that fit, or `None` with nothing to add.

    Notes this window already carries are excluded from the search, and their passages let the
    reranker score a redundant note low. While `breaker` is open there is no search and no wait.
    """
    query = recall_query(reversed(conversation))
    if not query or settings.memory_recall_inject_max == 0 or not breaker.admits():
        return None
    started = breaker.timers.monotonic()
    try:
        hits = await memory.search(
            query,
            k=settings.memory_recall_inject_max,
            exclude=tuple(sorted(seen.memory)),
            context_blocks=_context_blocks(seen.memory),
            deadline_s=settings.memory_recall_deadline_seconds,
        )
    except TimeoutError:
        breaker.timed_out()
        hits = ()
    else:
        breaker.answered()
    picked = [hit for hit in hits if hit.score >= settings.memory_recall_inject_threshold]
    search_ms = round((breaker.timers.monotonic() - started) * 1000)
    logger.info(
        "[passive-recall] search {}ms, {} result(s) -> {} injected",
        search_ms,
        len(hits),
        len(picked),
        event="passive_recall",
        search_ms=search_ms,
        injected=len(picked),
    )
    if not picked:
        return None
    passages = {hit.path: hit.chunk[:MEMORY_CONTEXT_MAX_SNIPPET_CHARS] for hit in picked}
    text = f"{_FRAMING}\n\n" + "\n".join(map(_entry, picked))
    return text, RecallOffer(memory=MappingProxyType(passages))


def _context_blocks(passages: Mapping[str, str]) -> tuple[MemoryContextBlock, ...]:
    blocks = [
        MemoryContextBlock(path=path, snippet=passage)
        for path, passage in passages.items()
        if passage.strip()
    ]
    return tuple(blocks[-MEMORY_CONTEXT_MAX_BLOCKS:])


def _entry(hit: MemoryHit) -> str:
    header = f"- {hit.path} (score {hit.score:.2f})"
    if hit.description:
        header += f": {hit.description}"
    if not hit.chunk or hit.chunk == hit.description:
        return header
    passage = "\n".join(f"  > {line}" if line else "  >" for line in hit.chunk.splitlines())
    return f"{header}\n{passage}"
