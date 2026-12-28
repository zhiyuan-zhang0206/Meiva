"""When Memory Recall stops waiting for a search service that times out, and when it tries again."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest

from base.api_contracts.host.host_capability_wire import MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock
from base.clock.tests.manual_timers import ManualTimers
from base.host.env.agent_slices import AgentSlices
from meiva_meta_harness.agent_host.invocation.composer.memory_recall import recall_memory
from meiva_meta_harness.agent_host.invocation.composer.recall_breaker import (
    COOLDOWN_S,
    TIMEOUTS_TO_OPEN,
    RecallBreaker,
)
from meiva_meta_harness.agent_host.invocation.composer.recall_record import NOTHING_OFFERED
from meiva_meta_harness.agent_host.invocation.hosted_memory import AncestorChain, HostedMemory

_HIT = MemoryHit(path="a.md", description="", tags=(), score=0.9, chunk="Passage")


async def _no_ancestors() -> AncestorChain:
    return AncestorChain()


@dataclass
class _Service:
    """The Host's `memory-search`: it answers with `hits`, or is `down` and times out."""

    timers: ManualTimers
    down: bool = True
    hits: tuple[MemoryHit, ...] = (_HIT,)
    searches: int = 0
    during: Callable[[], None] = lambda: None

    async def __call__(
        self,
        query: str,
        *,
        k: int,
        exclude: tuple[str, ...],
        context_blocks: tuple[MemoryContextBlock, ...],
        deadline_s: float,
    ) -> tuple[MemoryHit, ...]:
        del query, k, exclude, context_blocks
        self.searches += 1
        self.during()
        if self.down:
            self.timers.advance(deadline_s)
            raise TimeoutError
        return self.hits


class _Recall:
    """Memory Recall on one Host, each call for another Agent."""

    def __init__(self) -> None:
        self.timers = ManualTimers()
        self.service = _Service(self.timers)
        self.breaker = RecallBreaker(self.timers)

    async def ask(self) -> bool:
        """Whether one input was offered a note."""
        found = await recall_memory(
            ("What did we decide?",),
            memory=HostedMemory("mini", Path("shared"), _no_ancestors, self.service),
            settings=AgentSlices.resolve({"llm_model": "fixture"}).memory,
            seen=NOTHING_OFFERED,
            breaker=self.breaker,
        )
        return found is not None

    async def outage(self) -> None:
        for _ in range(TIMEOUTS_TO_OPEN):
            assert not await self.ask()
        assert self.service.searches == TIMEOUTS_TO_OPEN


@pytest.fixture
def recall() -> _Recall:
    return _Recall()


async def test_repeated_timeouts_stop_the_search_and_the_wait(recall: _Recall) -> None:
    await recall.outage()
    paused_at = recall.timers.monotonic()
    recall.timers.advance(COOLDOWN_S - 1)
    assert not await recall.ask()
    assert recall.service.searches == TIMEOUTS_TO_OPEN
    assert recall.timers.monotonic() - paused_at == COOLDOWN_S - 1  # timing-guard: injected clock


async def test_a_probe_that_is_answered_resumes_recall(recall: _Recall) -> None:
    await recall.outage()
    recall.service.down = False
    recall.timers.advance(COOLDOWN_S)
    assert await recall.ask()
    assert await recall.ask()
    # Recovery starts the count again: one timeout fewer than the limit does not stop the search.
    recall.service.down = True
    for _ in range(TIMEOUTS_TO_OPEN - 1):
        assert not await recall.ask()
    recall.service.down = False
    assert await recall.ask()


async def test_a_probe_that_times_out_starts_another_cooldown(recall: _Recall) -> None:
    await recall.outage()
    recall.timers.advance(COOLDOWN_S)
    assert not await recall.ask()
    recall.service.down = False
    recall.timers.advance(COOLDOWN_S - 1)
    assert not await recall.ask()
    assert recall.service.searches == TIMEOUTS_TO_OPEN + 1
    recall.timers.advance(1)
    assert await recall.ask()


# meiva:note
# The search says whether it timed out. The clock does not: a timer may fire a moment before the
# deadline, and an answer may arrive a moment after it.
async def test_a_timeout_counts_whatever_the_clock_reads(recall: _Recall) -> None:
    def fires_early() -> None:
        raise TimeoutError

    recall.service.during = fires_early
    await recall.outage()
    assert recall.timers.monotonic() == 0
    assert not await recall.ask()
    assert recall.service.searches == TIMEOUTS_TO_OPEN


async def test_a_slow_answer_without_hits_is_not_a_timeout(recall: _Recall) -> None:
    recall.service.down, recall.service.hits = False, ()
    recall.service.during = lambda: recall.timers.advance(6)
    for _ in range(TIMEOUTS_TO_OPEN + 1):
        assert not await recall.ask()
    assert recall.service.searches == TIMEOUTS_TO_OPEN + 1


async def test_only_one_input_probes_at_a_time(recall: _Recall) -> None:
    await recall.outage()
    recall.timers.advance(COOLDOWN_S)
    others: list[bool] = []
    recall.service.during = lambda: others.append(recall.breaker.admits())
    recall.service.down = False
    assert await recall.ask()
    assert others == [False]


async def test_a_cancelled_probe_leaves_the_next_cooldown_to_try_again(recall: _Recall) -> None:
    def cancelled() -> None:
        raise asyncio.CancelledError

    await recall.outage()
    recall.timers.advance(COOLDOWN_S)
    recall.service.during = cancelled
    with pytest.raises(asyncio.CancelledError):
        _ = await recall.ask()
    recall.service.during, recall.service.down = (lambda: None), False
    assert not await recall.ask()
    recall.timers.advance(COOLDOWN_S)
    assert await recall.ask()


@pytest.mark.parametrize("hits", [(_HIT,), ()], ids=["a hit", "nothing found"])
async def test_any_answer_resets_the_count(recall: _Recall, hits: tuple[MemoryHit, ...]) -> None:
    recall.service.hits = hits
    for _ in range(3):
        recall.service.down = True
        for _ in range(TIMEOUTS_TO_OPEN - 1):
            assert not await recall.ask()
        recall.service.down = False
        assert await recall.ask() is bool(hits)
    assert recall.service.searches == 3 * TIMEOUTS_TO_OPEN
