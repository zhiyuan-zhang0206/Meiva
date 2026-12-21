"""Passive memory recall: content-triggered injection of memory-pool notes.

Where `memory_index_note` (this plugin's `notes.py`) keeps the standing index
(MEMORY.md) permanently in front of the agent, passive recall reaches into the
*rest* of the pool: before a turn woken by new inbound, it asks the host that runs
the agent to search the pool with the recent conversation as the query, and injects
the notes whose score reaches `memory_recall_inject_threshold`, as a system-styled
note. The host answers a recall search via the two-stage `memory-search` pipeline
(Stage 1 `gemini-embedding-2` Top-20 with raw cosine pre-gate; Stage 2 single-request
`gemini-decision-2` rerank with prior-turn `<memory_block>` context-window deduplication).
Each injected note carries its pool-relative path, its
frontmatter description (empty when absent, never synthesized from title/body), its
score (Decision 2 probability) and the passage that matched. The agent sees relevant durable notes surface on
their own, without having to call `meiva.memory.search`.

A removable layer: gated by the agent's `passive_memory_recall_enabled` slice field (default
on), and a no-op whenever the search does not come back with results -- index
down, no host connection, host refusing, feature off -- so the call site degrades
to nothing rather than failing the turn (the next turn tries again). It runs before
the LLM on every inbound turn, so a search failure that escaped would kill the agent
process, not just the recall. Same-window dedup is the caller's job (it passes the
paths and bounded snippets injected in the current context window in and persists the ones this call added);
Stage 1 excludes the paths and Stage 2 deduplicates semantically against the snippets.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Collection, Mapping
from pathlib import Path, PurePosixPath
from typing import NamedTuple

from langchain_core.messages import AnyMessage, HumanMessage

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.api_contracts.host.host_capability_wire import MemoryHit, SearchMemory
from base.api_contracts.memory_search import (
    EXCLUDED_MEMORY_BASENAMES,
    MEMORY_CONTEXT_MAX_SNIPPET_CHARS,
    MemoryContextBlock,
)
from base.host.env.agent_slices import AgentSlices
from base.log import logger
from meiva.support.context import MeivaContext
from meiva.support.host_sdk import HostSDKError, host_sdk_client
from meiva_harness.agent.graph.recall.memory_note import SearchHit, qualifying, render_note_text
from meiva_harness.agent.messages import NoteTag, harness_note_message
from meiva_harness.agent.preparation.recall.memory import memory_request
from meiva_harness.input_composer.recall.conversation_query import build_conversation_query


class PassiveRecall(NamedTuple):
    """Result of a passive recall pass.

    note: the system-styled human message to inject.
    paths: the memory-pool-relative note paths it lists -- the caller records
        these so the same note is not injected again this session.
    blocks: the bounded path -> snippet entries recorded for Stage-2 semantic
        deduplication on subsequent recall turns in the same context window.
    """

    note: HumanMessage
    paths: set[str]
    blocks: dict[str, str]


async def _search_or_none(
    query: str,
    k: int,
    *,
    exclude: Collection[str],
    cosine_pregate: float,
    context_blocks: tuple[MemoryContextBlock, ...],
    deadline: float,
    ctx: MeivaContext,
) -> tuple[MemoryHit, ...] | None:
    """The `k` best results outside `exclude`, or None when the search is unavailable or failed.

    `deadline` is the pass's whole budget: it travels in the request, so the host stops the
    search when the pass gives up, and bounds the wait here. The search runs on the host that runs this agent; a process
    the host did not launch has no search to reach.
    """
    host = host_sdk_client(ctx.require_environ())
    if host is None:
        return None
    try:
        request = SearchMemory(
            query=query,
            k=k,
            purpose="recall",
            exclude=tuple(sorted(exclude)),
            cosine_pregate=cosine_pregate,
            context_blocks=context_blocks,
            deadline_seconds=deadline,
        )
    except ValueError as exc:
        # A window that outgrew the host's request bounds: recall cannot run until the next
        # compaction resets the record, which nobody designed for, so it is logged as an error.
        logger.error(
            "[{label}] {body}",
            label="passive-recall",
            body=f"memory search request out of bounds: {exc}",
            event="passive_recall",
        )
        return None
    try:
        async with asyncio.timeout(deadline):
            return await asyncio.to_thread(host.search_memory, request)
    except (HostSDKError, TimeoutError) as exc:
        # Recall is an enhancement; a memory-index outage or a host that cannot answer now must
        # not crash the turn. Skip this turn and let the next one retry.
        logger.debug(
            "[{label}] {body}",
            label="passive-recall",
            body=f"memory search unavailable: {exc!r}",
            event="passive_recall",
        )
        return None


async def passive_memory_recall(
    messages: Collection[AnyMessage],
    *,
    agent: AgentSlices,
    context: MeivaContext,
    memory_root: Path,
    injected_paths: Collection[str] = frozenset(),
    injected_blocks: Mapping[str, str] | None = None,
) -> PassiveRecall | None:
    """Search the memory pool on the recent conversation and render the notes that
    clear the score threshold as a note to inject, or `None` when there is nothing
    to add.

    `None` when: the feature is disabled, the conversation yields no query, the
    search failed (index unavailable, no host connection, or the host refused), or no match both reaches `memory_recall_inject_threshold`
    and is new to this window and present on this machine. `injected_paths` and the
    returned `PassiveRecall.paths` are memory-pool-relative.

    Never raises on a failed search: the caller is a before_llm hook, so an
    exception here ends the agent process rather than the recall.
    """
    memory = agent.memory
    if not memory.passive_memory_recall_enabled:
        return None
    if memory.memory_recall_inject_max == 0:
        return None
    request = memory_request(
        build_conversation_query(messages),
        memory,
        excluded=injected_paths,
        injected_blocks=injected_blocks,
    )
    if request is None:
        return None
    # Notes injected earlier in this context window are excluded from the search itself: they neither
    # take a result slot nor cost a ranking request, so one pass costs the same at any age.
    search_started = time.monotonic()
    results = await _search_or_none(
        request.query,
        request.limit,
        exclude=request.exclude,
        cosine_pregate=request.cosine_pregate,
        context_blocks=request.context_blocks,
        deadline=request.deadline,
        ctx=context,
    )
    if results is None:
        return None
    search_ms = round((time.monotonic() - search_started) * 1000)

    picked = qualifying(
        [SearchHit(item.path, item.description, item.score, item.chunk) for item in results],
        threshold=request.threshold,
        limit=request.limit,
        present={item.path for item in results if (memory_root / item.path).is_file()},
    )
    # The search leg sits in front of the turn's first LLM, so its duration is logged.
    logger.info(
        "[{label}] {body}",
        label="passive-recall",
        body=f"search {search_ms}ms, {len(results)} result(s) -> {len(picked)} injected",
        event="passive_recall",
        search_ms=search_ms,
        injected=len(picked),
    )
    if not picked:
        return None

    inputs = TimestampPolicy.from_clock(
        context.require_clock(), timestamps_enabled=agent.read("general", "message_timestamps")
    )
    now = inputs.require_now()
    note = harness_note_message(
        content=render_note_text(picked),
        tag=NoteTag.MEMORY,
        picked_up_at=now,
        created_at=now,
        inputs=inputs,
    )
    blocks = {
        item.path: item.chunk[:MEMORY_CONTEXT_MAX_SNIPPET_CHARS]
        for item in picked
        if item.chunk.strip() and PurePosixPath(item.path).name not in EXCLUDED_MEMORY_BASENAMES
    }
    return PassiveRecall(note=note, paths={item.path for item in picked}, blocks=blocks)
