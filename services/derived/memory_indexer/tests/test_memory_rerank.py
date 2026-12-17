"""The second search stage: restoring chunk text, batching, ranking and failure semantics.

The decision model is replaced by fakes at the two seams `rerank.py` confines it to
(`decision_limits` and `ask_relevance`) and, for the error mapping, at `decide` itself.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.api_contracts.agent_contract import IndexerUnavailable
from base.api_contracts.memory_search import MemorySearchPurpose
from base.config.domains.services.settings import ServiceSettings
from base.lm.catalog import CatalogBuilder, ModelCatalog
from base.lm.catalog.decide.types import (
    FALSE,
    TRUE,
    Decision,
    DecisionModelSpec,
    DecisionRequestError,
    DecisionResult,
    Question,
    YesNo,
)
from base.lm.catalog.provider_contract import DecisionProviderContribution, PriceRates
from base.lm.pricing.archive import load_archive
from base.lm.providers.registry import build_model_catalog
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from base.packages.tests.model_catalog import inert_keys
from base.paths import meiva_home
from services.derived.memory_indexer import rerank
from services.derived.memory_indexer.backends.base import KIND_BODY, KIND_DESC, ChunkHit
from services.derived.memory_indexer.chunking import chunk_text

_MODEL = "m-1"

_NOTE = """---
type: Memory
description: Gateway deploy runbook
tags:
- type/reference
- ops
---

First paragraph about restarting the gateway.

Second paragraph about rolling back.
"""


@pytest.fixture
def catalog() -> ModelCatalog:
    return build_model_catalog(home=meiva_home())


def _write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _hit(root: Path, rel: str, kind: str = KIND_BODY, idx: int = 0) -> ChunkHit:
    return ChunkHit(str(root / rel), kind, idx, 0.5)


# meiva:note
# Stands in for the decision provider: probability by a marker in the state,
# default 0; records every call and the most requests in flight at once.
class _FakeJudge:
    def __init__(
        self,
        rule: Mapping[str, float] | None = None,
        default: float = 0.0,
        *,
        on_decide: Callable[[str, Mapping[str, Question]], Awaitable[DecisionResult]] | None = None,
    ) -> None:
        self.rule = dict(rule or {})
        self.default = default
        self._on_decide = on_decide
        self.calls: list[tuple[str, str, YesNo]] = []
        self.in_flight = 0
        self.max_in_flight = 0

    async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
        ((qid, question),) = questions.items()
        assert isinstance(question, YesNo)
        self.calls.append((_MODEL, state, question))
        self.in_flight += 1
        self.max_in_flight = max(self.max_in_flight, self.in_flight)
        try:
            if self._on_decide is not None:
                return await self._on_decide(state, questions)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            prob = next((p for marker, p in self.rule.items() if marker in state), self.default)
            top = TRUE if prob >= 0.5 else FALSE
            return DecisionResult(
                decisions={qid: Decision(top=top, probabilities={TRUE: prob, FALSE: 1.0 - prob})},
                input_tokens=10,
            )
        finally:
            self.in_flight -= 1


def _catalog_for(judge: _FakeJudge) -> ModelCatalog:
    builder = CatalogBuilder(load_archive())
    builder.install_decision(
        "fake",
        DecisionProviderContribution(
            prefix="m-",
            display_name="Fake",
            key_env="FAKE_API_KEY",
            build=lambda _ctx: judge,
            models={_MODEL: DecisionModelSpec(context_window=32000)},
            pricing={
                _MODEL: PriceRates(
                    cache_miss=0.1,
                    cache_hit=0.01,
                    output=0.0,
                    source_url="https://example.com",
                    source_checked_at="2026-10-01",
                    vendor="fake",
                )
            },
        ),
    )
    return builder.build()


def _now() -> datetime:
    return datetime(2026, 8, 17, tzinfo=UTC)


async def _rank(
    tmp_path: Path,
    judge: _FakeJudge,
    hits: list[ChunkHit],
    *,
    query: str = "q",
    purpose: MemorySearchPurpose = "recall",
    k: int = 5,
    limit: int = 30,
    exclude: frozenset[str] = frozenset(),
) -> list[rerank.RankedChunk]:
    cat = _catalog_for(judge)
    return await rerank.rerank(
        query,
        hits,
        purpose=purpose,
        model=_MODEL,
        catalog=cat,
        keys=inert_keys(cat),
        k=k,
        limit=limit,
        exclude=exclude,
        memory_root=tmp_path,
        reports=rerank.UnreadableReports(),
        now=_now,
    )


# ── chunk_text ──


def test_chunk_text_restores_each_indexed_row() -> None:
    assert chunk_text(_NOTE, KIND_DESC, 0) == "Gateway deploy runbook"
    body = chunk_text(_NOTE, KIND_BODY, 0)
    assert body is not None
    assert "restarting the gateway" in body
    assert "rolling back" in body  # short note: one chunk holds both paragraphs


def test_chunk_text_is_none_for_a_row_the_file_no_longer_has() -> None:
    assert chunk_text(_NOTE, KIND_BODY, 5) is None
    assert chunk_text("no frontmatter, only body", KIND_DESC, 0) == "no frontmatter, only body"
    assert chunk_text("   \n\n  ", KIND_DESC, 0) is None


def test_chunk_text_indexes_long_bodies_by_the_indexer_rules() -> None:
    paragraphs = [f"paragraph {i} " + "x" * 900 for i in range(6)]
    content = "---\ntype: Memory\n---\n\n" + "\n\n".join(paragraphs)
    first, second = chunk_text(content, KIND_BODY, 0), chunk_text(content, KIND_BODY, 1)
    assert first is not None and second is not None and first != second
    assert chunk_text(content, KIND_BODY, 99) is None


# ── ranking ──


async def test_rerank_orders_by_probability_and_returns_the_scored_chunk(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "ops/runbook.md", _NOTE)
    _write(tmp_path, "other.md", "---\ntype: Memory\n---\n\nLunch menu for Friday.")
    judge = _FakeJudge({"Lunch menu": 0.2, "restarting the gateway": 0.9})

    ranked = await _rank(
        tmp_path,
        judge,
        # vector order puts the irrelevant note first
        [_hit(tmp_path, "other.md"), _hit(tmp_path, "ops/runbook.md")],
        query="how do I restart the gateway",
    )

    assert [item.path for item in ranked] == ["ops/runbook.md", "other.md"]
    assert [item.score for item in ranked] == [0.9, 0.2]
    top = ranked[0]
    assert top.description == "Gateway deploy runbook"
    assert top.tags == ["type/reference", "ops"]
    assert "restarting the gateway" in top.chunk


async def test_rerank_truncates_to_k_and_keeps_vector_order_on_ties(
    tmp_path: Path,
) -> None:
    for name in ("a", "b", "c"):
        _write(tmp_path, f"{name}.md", f"---\ntype: Memory\n---\n\nbody {name}")
    judge = _FakeJudge({"body c": 0.9}, default=0.4)

    ranked = await _rank(tmp_path, judge, [_hit(tmp_path, f"{n}.md") for n in "abc"], k=2)
    assert [item.path for item in ranked] == ["c.md", "a.md"]


async def test_each_candidate_is_its_own_request_with_its_own_state(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "ops/runbook.md", _NOTE)
    _write(tmp_path, "b.md", "---\ntype: Memory\n---\n\nbody b")
    judge = _FakeJudge()

    await _rank(
        tmp_path,
        judge,
        [_hit(tmp_path, "ops/runbook.md"), _hit(tmp_path, "b.md")],
        query="the query",
    )

    assert len(judge.calls) == 2
    by_path = {
        ("ops/runbook.md" if "ops/runbook.md" in s else "b.md"): s for _, s, _ in judge.calls
    }
    runbook, other = by_path["ops/runbook.md"], by_path["b.md"]
    # the query comes first, then exactly one candidate note: path, description, excerpt
    assert runbook.index("the query") < runbook.index("path: ops/runbook.md")
    assert "b.md" not in runbook and "ops/runbook.md" not in other
    assert "description: Gateway deploy runbook" in runbook
    assert "description: body b" in other
    assert "restarting the gateway" in runbook.split("excerpt:\n", 1)[1]
    assert {model for model, _, _ in judge.calls} == {_MODEL}


async def test_description_row_hit_is_shown_as_its_excerpt(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "ops/runbook.md", _NOTE)
    judge = _FakeJudge()

    await _rank(tmp_path, judge, [_hit(tmp_path, "ops/runbook.md", KIND_DESC)])

    assert judge.calls[0][1].endswith("excerpt:\nGateway deploy runbook")


def test_excerpt_is_capped_in_the_state() -> None:
    candidate = rerank.Candidate("n.md", "z" * 5000, "d", [])
    state = rerank.pair_state("q", candidate, "search")
    assert state.count("z") == 1800


async def test_purpose_selects_the_state_lead_in_and_the_question(
    tmp_path: Path,
) -> None:
    _write(tmp_path, "a.md", "---\ntype: Memory\n---\n\nbody a")
    seen: dict[str, tuple[str, YesNo]] = {}
    for purpose in ("recall", "search"):
        judge = _FakeJudge()
        await _rank(tmp_path, judge, [_hit(tmp_path, "a.md")], query="Q!", purpose=purpose)
        _, state, question = judge.calls[0]
        seen[purpose] = (state, question)

    leads = {state.splitlines()[0] for state, _ in seen.values()}
    questions = {question for _, question in seen.values()}
    assert len(leads) == len(questions) == 2
    for state, question in seen.values():
        assert "Q!" in state
        assert question.question and question.true_if and question.false_if
    # meiva:note
    # The recall and search state keeps its calibrated shape.
    assert "\n\nCandidate memory note:\n" in seen["recall"][0]
    assert "\n\nCandidate memory note:\n" in seen["search"][0]
    for _state, question in seen.values():
        assert "not enough" not in question.question.lower()
        assert "loosely related" not in question.false_if.lower()


async def test_rerank_deduplicates_multiple_chunks_per_file_keeping_highest_score(
    tmp_path: Path,
) -> None:
    sections = [
        "## Overview\n\nIntroductory overview about general workspace conventions.",
        "## Routine\n\nMiddle background paragraph covering routine operations.",
        "## Single Writer\n\nCritical single-writer architecture rule for shared state.",
    ]
    _write(
        tmp_path,
        "engineering-rulings.md",
        "---\ndescription: Engineering rulings\n---\n\n" + "\n\n".join(sections),
    )
    _write(tmp_path, "other.md", "---\ndescription: Other note\n---\n\nOther body.")
    judge = _FakeJudge(
        {
            "Introductory overview": 0.35,
            "Critical single-writer architecture rule": 0.95,
            "Other body.": 0.70,
        }
    )

    ranked = await _rank(
        tmp_path,
        judge,
        [
            _hit(tmp_path, "engineering-rulings.md", KIND_BODY, 0),
            _hit(tmp_path, "other.md", KIND_BODY, 0),
            _hit(tmp_path, "engineering-rulings.md", KIND_BODY, 2),
        ],
        query="shared state single-writer rule",
        k=5,
        limit=10,
    )

    assert len(judge.calls) == 3
    assert [item.path for item in ranked] == ["engineering-rulings.md", "other.md"]
    assert [item.score for item in ranked] == [0.95, 0.70]
    assert "Critical single-writer architecture rule" in ranked[0].chunk


async def test_multi_chunk_candidates_respect_limit_budget(
    tmp_path: Path,
) -> None:
    sections = ["## Part 0\n\nchunk zero", "## Part 1\n\nchunk one"]
    for name in ("a", "b", "c"):
        _write(tmp_path, f"{name}.md", "\n\n".join(sections))
    hits = [
        _hit(tmp_path, "a.md", KIND_BODY, 0),
        _hit(tmp_path, "a.md", KIND_BODY, 1),
        _hit(tmp_path, "b.md", KIND_BODY, 0),
        _hit(tmp_path, "b.md", KIND_BODY, 1),
        _hit(tmp_path, "c.md", KIND_BODY, 0),
    ]
    judge = _FakeJudge({}, default=0.6)

    ranked = await _rank(tmp_path, judge, hits, k=5, limit=3)

    assert len(judge.calls) == 3
    assert [item.path for item in ranked] == ["a.md", "b.md"]


async def test_recall_and_search_are_billed_as_memory_rerank(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    _write(tmp_path, "a.md", "---\ntype: Memory\n---\n\nbody a")
    kinds: dict[str, list[str]] = {}
    before = 0
    for purpose in ("recall", "search"):
        judge = _FakeJudge()
        await _rank(tmp_path, judge, [_hit(tmp_path, "a.md")], purpose=purpose)
        events = loguru_records.events("llm_usage")[before:]
        before += len(events)
        kinds[purpose] = [event["extra"]["usage_kind"] for event in events]
    assert kinds == {
        "recall": ["memory_rerank"],
        "search": ["memory_rerank"],
    }


async def test_stale_hits_are_skipped(
    tmp_path: Path,
) -> None:
    """A deleted file, an unreadable file and a chunk the file no longer has are dropped."""
    _write(tmp_path, "live.md", "---\ntype: Memory\n---\n\nlive body")
    _write(tmp_path, "short.md", "---\ntype: Memory\n---\n\nshort body")
    (tmp_path / "binary.md").write_bytes(b"\xff\xfe\x00bad")
    judge = _FakeJudge({}, default=0.5)

    ranked = await _rank(
        tmp_path,
        judge,
        [
            _hit(tmp_path, "gone.md"),
            _hit(tmp_path, "binary.md"),
            _hit(tmp_path, "short.md", KIND_BODY, 7),
            _hit(tmp_path, "live.md"),
        ],
    )
    assert [item.path for item in ranked] == ["live.md"]
    assert len(judge.calls) == 1


# meiva:note
# Passive recall searches once per agent turn: an unreadable note that keeps ranking must
# report once per process, not once per search. Both classes are covered — a decode error
# and an OSError — and both files stay ranked out of every search.
def test_unreadable_notes_are_reported_once_per_process(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    (tmp_path / "binary.md").write_bytes(b"\xff\xfe\x00bad")
    (tmp_path / "blocked.md").mkdir()
    hits = [_hit(tmp_path, "binary.md"), _hit(tmp_path, "blocked.md")]
    reports = rerank.UnreadableReports()

    assert rerank.load_candidates(hits, tmp_path, frozenset(), 30, reports) == []
    (reported,) = loguru_records.events("memory_search_rerank")
    assert reported["extra"]["n"] == 2
    assert reported["extra"]["first"].startswith("binary.md: ")

    assert rerank.load_candidates(hits, tmp_path, frozenset(), 30, reports) == []
    assert len(loguru_records.events("memory_search_rerank")) == 1


# meiva:note
# The suppression is per path, not per process-wide mute: a note that becomes unreadable
# later still reports. `n` stays the count this search skipped, so a partly-suppressed search
# does not understate what it ranked out.
def test_a_note_that_newly_becomes_unreadable_is_reported(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    (tmp_path / "binary.md").write_bytes(b"\xff\xfe\x00bad")
    reports = rerank.UnreadableReports()
    rerank.load_candidates([_hit(tmp_path, "binary.md")], tmp_path, frozenset(), 30, reports)
    (tmp_path / "blocked.md").mkdir()

    rerank.load_candidates(
        [_hit(tmp_path, "binary.md"), _hit(tmp_path, "blocked.md")],
        tmp_path,
        frozenset(),
        30,
        reports,
    )

    first, second = loguru_records.events("memory_search_rerank")
    assert first["extra"]["n"] == 1
    assert first["extra"]["first"].startswith("binary.md: ")
    assert second["extra"]["n"] == 2
    assert second["extra"]["first"].startswith("blocked.md: ")


# ── how many notes are ranked ──


def _numbered_notes(root: Path, count: int) -> list[ChunkHit]:
    hits: list[ChunkHit] = []
    for i in range(count):
        _write(root, f"n{i}.md", f"---\ntype: Memory\n---\n\nbody {i}")
        hits.append(_hit(root, f"n{i}.md"))
    return hits


async def test_at_most_limit_candidates_are_ranked_whatever_k_is(
    tmp_path: Path,
) -> None:
    hits = _numbered_notes(tmp_path, 12)
    judge = _FakeJudge()

    ranked = await _rank(tmp_path, judge, hits, k=100, limit=5)

    assert len(judge.calls) == 5
    assert [item.path for item in ranked] == [f"n{i}.md" for i in range(5)]


async def test_excluded_notes_are_neither_read_nor_ranked_and_take_no_slot(
    tmp_path: Path,
) -> None:
    hits = _numbered_notes(tmp_path, 12)
    judge = _FakeJudge()

    ranked = await _rank(
        tmp_path, judge, hits, k=100, limit=5, exclude=frozenset({"n0.md", "n2.md", "n3.md"})
    )

    assert [item.path for item in ranked] == ["n1.md", "n4.md", "n5.md", "n6.md", "n7.md"]
    assert len(judge.calls) == 5
    assert not any(f"body {i}" in state for i in (0, 2, 3) for _m, state, _q in judge.calls)


async def test_a_stale_hit_does_not_take_one_of_the_limited_slots(
    tmp_path: Path,
) -> None:
    hits = [_hit(tmp_path, "gone.md"), *_numbered_notes(tmp_path, 4)]

    ranked = await _rank(tmp_path, _FakeJudge(), hits, k=100, limit=2)

    assert [item.path for item in ranked] == ["n0.md", "n1.md"]


async def test_exclusion_matches_the_pool_relative_path_of_an_index_path(
    tmp_path: Path,
) -> None:
    """The index stores absolute paths; an excluded path is pool-relative."""
    hits = _numbered_notes(tmp_path, 2)
    _write(tmp_path, "sub/n0.md", "---\ntype: Memory\n---\n\nnested")

    ranked = await _rank(
        tmp_path, _FakeJudge(), [*hits, _hit(tmp_path, "sub/n0.md")], exclude=frozenset({"n0.md"})
    )

    assert sorted(item.path for item in ranked) == ["n1.md", "sub/n0.md"]


async def test_cancelling_a_search_cancels_the_requests_still_running(
    tmp_path: Path,
) -> None:
    hits = _numbered_notes(tmp_path, 8)
    started = asyncio.Event()
    cancelled: list[str] = []

    async def never_answers(state: str, _questions: Mapping[str, Question]) -> DecisionResult:
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancelled.append(state)
            raise
        raise AssertionError("unreachable")

    judge = _FakeJudge(on_decide=never_answers)
    search = asyncio.create_task(_rank(tmp_path, judge, hits))
    await asyncio.wait_for(started.wait(), timeout=5)
    await asyncio.sleep(0)

    search.cancel()
    with pytest.raises(asyncio.CancelledError):
        await search

    assert len(cancelled) == 8


def test_description_and_tags_survive_malformed_frontmatter(tmp_path: Path) -> None:
    """A note that says nothing usable about itself surfaces empty metadata, never a crash:
    non-string values coerce, malformed frontmatter is a plain body."""
    _write(tmp_path, "scalar.md", "---\ndescription: 123\ntags: 5\n---\nbody text\n")
    _write(tmp_path, "bad_yaml.md", "---\ntags: [unclosed\n---\nbody text\n")
    _write(tmp_path, "plain.md", "# Just a heading\n")
    hits = [
        _hit(tmp_path, "scalar.md", KIND_DESC),
        *(_hit(tmp_path, n) for n in ("bad_yaml.md", "plain.md")),
    ]

    scalar, bad_yaml, plain = rerank.load_candidates(
        hits, tmp_path, frozenset(), 30, rerank.UnreadableReports()
    )

    assert (scalar.description, scalar.tags, scalar.chunk) == ("123", [], "123")
    assert (bad_yaml.description, bad_yaml.tags) == ("", [])
    assert (plain.description, plain.tags, plain.chunk) == (
        "Just a heading",
        [],
        "# Just a heading",
    )


async def test_no_candidates_asks_no_question(
    tmp_path: Path,
) -> None:
    judge = _FakeJudge()
    assert await _rank(tmp_path, judge, []) == []
    assert judge.calls == []


# ── concurrency ──


async def test_requests_run_concurrently_up_to_the_cap(
    tmp_path: Path,
) -> None:
    count = rerank.MAX_CONCURRENT_DECISIONS * 2 + 3
    hits: list[ChunkHit] = []
    for i in range(count):
        _write(tmp_path, f"n{i}.md", f"---\ntype: Memory\n---\n\nbody {i}")
        hits.append(_hit(tmp_path, f"n{i}.md"))
    judge = _FakeJudge()

    ranked = await _rank(tmp_path, judge, hits, k=count, limit=count)

    assert len(judge.calls) == count
    assert len(ranked) == count
    assert 1 < judge.max_in_flight <= rerank.MAX_CONCURRENT_DECISIONS


def test_default_candidates_all_go_out_together() -> None:
    """The recall-first default depth (50) fits under the concurrency cap, so a
    default search sends every request at once in a single wave."""
    candidates = ServiceSettings.from_environment({}).memory_rerank_candidates
    assert candidates == 50
    assert rerank.MAX_CONCURRENT_DECISIONS == 50
    assert candidates <= rerank.MAX_CONCURRENT_DECISIONS


# ── failure ──


async def test_a_failed_request_fails_the_search_with_the_cause(
    tmp_path: Path,
) -> None:
    for name in ("a", "b", "c"):
        _write(tmp_path, f"{name}.md", f"---\ntype: Memory\n---\n\nbody {name}")

    async def failing(_state: str, _questions: Mapping[str, Question]) -> DecisionResult:
        raise DecisionRequestError("jev returned 503")

    judge = _FakeJudge(on_decide=failing)
    with pytest.raises(IndexerUnavailable, match=r"memory rerank failed \(m-1\).*jev returned 503"):
        await _rank(tmp_path, judge, [_hit(tmp_path, f"{n}.md") for n in "abc"])


async def test_ask_relevance_reads_the_true_probability_and_clamps(
    loguru_records: LogRecords,
) -> None:
    seen: dict[str, object] = {}
    answers = iter(
        [
            Decision(top=TRUE, probabilities={TRUE: 1.0000000005, FALSE: 0.0}),
            Decision(top=FALSE, probabilities={TRUE: 0.3, FALSE: 0.7}),
        ]
    )

    async def fake_decide(state: str, questions: Mapping[str, Question]) -> DecisionResult:
        seen.update(state=state, ids=set(questions))
        return DecisionResult(
            decisions={next(iter(questions)): next(answers)},
            input_tokens=10,
        )

    judge = _FakeJudge(on_decide=fake_decide)
    cat = _catalog_for(judge)
    question = YesNo("q?", "yes", "no")
    kind = "memory_rerank"
    assert (
        await rerank.ask_relevance(
            _MODEL,
            "the state",
            question,
            catalog=cat,
            keys=inert_keys(cat),
            usage_kind=kind,
            now=_now,
        )
        == 1.0
    )
    assert (
        await rerank.ask_relevance(
            _MODEL,
            "the state",
            question,
            catalog=cat,
            keys=inert_keys(cat),
            usage_kind=kind,
            now=_now,
        )
        == 0.3
    )
    assert judge.calls[0][0] == _MODEL
    assert seen["state"] == "the state"
    assert loguru_records.events("llm_usage")[-1]["extra"]["usage_kind"] == kind
    assert len(seen["ids"]) == 1  # pyright: ignore[reportArgumentType]


async def test_unknown_decision_model_is_a_clear_error(catalog: ModelCatalog) -> None:
    with pytest.raises(IndexerUnavailable, match=r"memory rerank failed.*not-a-decision-model"):
        await rerank.ask_relevance(
            "not-a-decision-model",
            "state",
            YesNo("q?", "yes", "no"),
            catalog=catalog,
            keys=inert_keys(catalog),
            usage_kind="memory_rerank",
            now=_now,
        )


def test_unreadable_candidate_is_reported_not_silently_dropped(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    _write(tmp_path, "readable.md", "---\ntype: Memory\n---\n\nbody text\n")
    unreadable = _write(tmp_path, "locked.md", "---\ntype: Memory\n---\n\nsecret\n")
    unreadable.chmod(0o000)
    hits = [_hit(tmp_path, "locked.md"), _hit(tmp_path, "readable.md")]
    try:
        candidates = rerank.load_candidates(
            hits, tmp_path, frozenset(), 30, rerank.UnreadableReports()
        )
    finally:
        unreadable.chmod(0o600)

    assert [candidate.path for candidate in candidates] == ["readable.md"]
    [event] = loguru_records.events("memory_search_rerank")
    assert event["level"].name == "WARNING"
    assert event["extra"]["n"] == 1
    assert "locked.md" in event["extra"]["first"]
