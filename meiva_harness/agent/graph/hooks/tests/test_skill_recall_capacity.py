# meiva:note
# The default provider's per-request question cap (Liquid AI: 128) is handled via parallel batching
# in skill recall, while token-capacity exhaustion still degrades at recall's existing safe-skip boundary.
from __future__ import annotations

import asyncio
import json
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime

import httpx
import pytest

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.capabilities import RecallCandidate
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.tests.configuration import defaults, fixture_slices
from base.lm.decision_types import (
    Decision,
    DecisionBinding,
    DecisionBuildContext,
    DecisionModelSpec,
    DecisionRequestError,
    DecisionResult,
    Question,
)
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.messages import InboundTimes, inbound_message
from meiva_harness.input_composer.recall.skill_recall import recall_skills
from meiva_harness.lm.providers.registry import build_model_catalog
from meiva_harness.lm.tests.packages.model_catalog import inert_keys

_DEFAULT_MODEL = "gemini-decision-2"
_LIQUID_MODEL = "liquid-d1.2-ultra"
_AT = datetime(2026, 11, 29, tzinfo=UTC)


async def test_liquid_provider_parallel_batches_over_128_skills_and_bills_each_batch(
    loguru_records: LogRecords,
) -> None:
    catalog = build_model_catalog(home=meiva_home())
    provider = catalog.decisions.provider_of(_LIQUID_MODEL)
    assert provider is not None
    original_build = provider.build
    batch_sizes: list[int] = []

    def handle_liquid(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.liquid.ai/decisions/v1/systemone"
        body = object_of(json.loads, request.content)
        assert is_object_dict(body)
        assert body["model"] == "d1.2-ultra"
        questions = body["questions"]
        assert is_object_dict(questions)
        assert 1 <= len(questions) <= 128
        batch_sizes.append(len(questions))
        answers = {
            qid: {"type": "noul", "noul": 0.94 if qid in {"skill0", "skill145"} else 0.05}
            for qid in questions
        }
        return httpx.Response(
            200,
            json={
                "model": "d1.2-ultra",
                "answers": answers,
                "usage": {"input_tokens": len(questions) * 100, "output_tokens": 0},
            },
        )

    def build(ctx: DecisionBuildContext) -> DecisionBinding:
        return original_build(replace(ctx, transport=httpx.MockTransport(handle_liquid)))

    catalog = replace(
        catalog,
        decisions=replace(
            catalog.decisions,
            providers={
                **catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    candidates = [RecallCandidate(f"skill{n}", "Synthetic skill", f"skill{n}") for n in range(150)]
    result = await recall_skills(
        [
            inbound_message(
                content="Find the skill for this synthetic request.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(arrived_at=None, picked_up_at=_AT),
            )
        ],
        candidates,
        agent=fixture_slices({"skill_recall_model": _LIQUID_MODEL}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(600373),
        created_at=_AT,
        inputs=TimestampPolicy.off(),
    )

    assert sorted(batch_sizes) == [22, 128]
    assert result is not None
    assert result.identifiers == {"skill0", "skill145"}
    usage_rows = loguru_records.extras(event="llm_usage")
    assert len(usage_rows) == 2
    assert {row["model"] for row in usage_rows} == {_LIQUID_MODEL}
    in_totals = [row["in_total"] for row in usage_rows]
    assert all(isinstance(total, int) for total in in_totals)
    assert sorted(total for total in in_totals if isinstance(total, int)) == [2200, 12800]
    assert loguru_records.extras(event="skill_recall", level="WARNING") == []


# meiva:note
# The shared agent host binds no agent to its logger, so the skip warning names its agent itself.
@pytest.mark.parametrize("count", [0, 10])
async def test_default_provider_token_capacity_safely_skips_recall_without_http(
    count: int, loguru_records: LogRecords
) -> None:
    catalog = build_model_catalog(home=meiva_home())
    provider = catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None
    original_build = provider.build
    builds: list[str] = []
    requests: list[httpx.Request] = []

    def unexpected(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("capacity rejection reached HTTP")

    def build(ctx: DecisionBuildContext) -> DecisionBinding:
        builds.append(ctx.model)
        return original_build(replace(ctx, transport=httpx.MockTransport(unexpected)))

    catalog = replace(
        catalog,
        decisions=replace(
            catalog.decisions,
            models={
                **catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(context_window=60, max_questions=128),
            },
            providers={
                **catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    result = await recall_skills(
        [
            inbound_message(
                content="Find the skill for this synthetic request.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(arrived_at=None, picked_up_at=_AT),
            )
        ],
        [RecallCandidate(f"skill{n}", "Synthetic skill", f"skill{n}") for n in range(count)],
        agent=fixture_slices({}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(600373),
        created_at=_AT,
        inputs=TimestampPolicy.off(),
    )
    assert result is None
    assert builds == []
    assert requests == []
    skips = loguru_records.extras(event="skill_recall", level="WARNING")
    assert [skip["agent_id"] for skip in skips] == ([agent_uuid(600373)] if count else [])


async def test_parallel_batches_run_concurrently_in_fixed_order_and_merge_scores() -> None:
    base_catalog = build_model_catalog(home=meiva_home())
    provider = base_catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None

    in_flight = 0
    peak_in_flight = 0
    both_started = asyncio.Event()
    started_batches: list[list[str]] = []
    scores = {"alpha": 0.4, "delta": 0.85, "epsilon": 0.95}

    class _ParallelBinding:
        async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
            del state
            nonlocal in_flight, peak_in_flight
            started_batches.append(list(questions))
            in_flight += 1
            peak_in_flight = max(peak_in_flight, in_flight)
            if in_flight >= 2:
                both_started.set()
            try:
                _ = await asyncio.wait_for(both_started.wait(), timeout=1.0)
                return DecisionResult(
                    {
                        qid: Decision(
                            top="true" if scores.get(qid, 0.0) >= 0.5 else "false",
                            probabilities={
                                "true": scores.get(qid, 0.0),
                                "false": 1.0 - scores.get(qid, 0.0),
                            },
                        )
                        for qid in questions
                    },
                    input_tokens=50,
                )
            finally:
                in_flight -= 1

    binding = _ParallelBinding()

    def build(_ctx: DecisionBuildContext) -> DecisionBinding:
        return binding

    catalog = replace(
        base_catalog,
        decisions=replace(
            base_catalog.decisions,
            models={
                **base_catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(context_window=65_536, max_questions=2),
            },
            providers={
                **base_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    candidates = [
        RecallCandidate(name, f"{name} desc", name)
        for name in ("alpha", "beta", "gamma", "delta", "epsilon")
    ]
    result = await recall_skills(
        [
            inbound_message(
                content="Find the skill for this synthetic request.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(arrived_at=None, picked_up_at=_AT),
            )
        ],
        candidates,
        agent=fixture_slices({"skill_recall_max": 2}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(600373),
        created_at=_AT,
        inputs=TimestampPolicy.off(),
    )

    assert peak_in_flight >= 2
    assert started_batches == [["alpha", "beta"], ["gamma", "delta"], ["epsilon"]]
    assert result is not None
    assert result.identifiers == {"epsilon", "delta"}


async def test_a_failing_batch_cancels_siblings_and_skips_cleanly(
    loguru_records: LogRecords,
) -> None:
    base_catalog = build_model_catalog(home=meiva_home())
    provider = base_catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None

    calls = 0
    cancelled = False

    class _FailingBatchBinding:
        async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
            del state, questions
            nonlocal calls, cancelled
            idx = calls
            calls += 1
            if idx == 0:
                try:
                    await asyncio.sleep(5.0)
                except asyncio.CancelledError:
                    cancelled = True
                    raise
            raise DecisionRequestError("batch 2 failed with HTTP 503")

    binding = _FailingBatchBinding()

    def build(_ctx: DecisionBuildContext) -> DecisionBinding:
        return binding

    catalog = replace(
        base_catalog,
        decisions=replace(
            base_catalog.decisions,
            models={
                **base_catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(context_window=65_536, max_questions=2),
            },
            providers={
                **base_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    candidates = [
        RecallCandidate(name, f"{name} desc", name) for name in ("alpha", "beta", "gamma", "delta")
    ]
    result = await recall_skills(
        [
            inbound_message(
                content="Find the skill for this synthetic request.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(arrived_at=None, picked_up_at=_AT),
            )
        ],
        candidates,
        agent=fixture_slices({}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(600373),
        created_at=_AT,
        inputs=TimestampPolicy.off(),
    )

    assert result is None
    assert cancelled is True
    assert any("batch 2 failed with HTTP 503" in msg for msg in loguru_records.messages("WARNING"))


async def test_multi_batch_over_max_request_tokens_makes_zero_http_and_returns_none(
    loguru_records: LogRecords,
) -> None:
    catalog = build_model_catalog(home=meiva_home())
    provider = catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None
    original_build = provider.build
    builds: list[str] = []
    requests: list[httpx.Request] = []

    def unexpected(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise AssertionError("pre-flight capacity rejection reached HTTP")

    def build(ctx: DecisionBuildContext) -> DecisionBinding:
        builds.append(ctx.model)
        return original_build(replace(ctx, transport=httpx.MockTransport(unexpected)))

    candidates = [
        RecallCandidate(f"skill{n}", "Synthetic skill", f"skill{n}") for n in range(128)
    ] + [RecallCandidate(f"skill{n}", "x" * 4_000, f"skill{n}") for n in range(128, 150)]
    catalog = replace(
        catalog,
        decisions=replace(
            catalog.decisions,
            models={
                **catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(
                    context_window=18_000,
                    max_request_tokens=20_000,
                    max_questions=128,
                ),
            },
            providers={
                **catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )

    result = await recall_skills(
        [
            inbound_message(
                content="Find the skill for this synthetic request.",
                source="user",
                inbound_id=1,
                body_start=0,
                times=InboundTimes(arrived_at=None, picked_up_at=_AT),
            )
        ],
        candidates,
        agent=fixture_slices({}, default_reader=defaults()),
        catalog=catalog,
        keys=inert_keys(catalog),
        agent_id=agent_uuid(600373),
        created_at=_AT,
        inputs=TimestampPolicy.off(),
    )

    assert result is None
    assert builds == []
    assert requests == []
    skips = loguru_records.extras(event="skill_recall", level="WARNING")
    assert [skip["agent_id"] for skip in skips] == [agent_uuid(600373)]
    assert any("request limit" in msg for msg in loguru_records.messages("WARNING"))


async def test_external_cancellation_propagates_and_cancels_all_parallel_batches() -> None:
    base_catalog = build_model_catalog(home=meiva_home())
    provider = base_catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None

    all_started = asyncio.Event()
    started = 0
    cancelled_batches: list[list[str]] = []

    class _CancellableBinding:
        async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
            del state
            nonlocal started
            started += 1
            if started == 2:
                all_started.set()
            try:
                await asyncio.sleep(5.0)
            except asyncio.CancelledError:
                cancelled_batches.append(list(questions))
                raise
            raise AssertionError("batch should have been cancelled")

    binding = _CancellableBinding()

    def build(_ctx: DecisionBuildContext) -> DecisionBinding:
        return binding

    catalog = replace(
        base_catalog,
        decisions=replace(
            base_catalog.decisions,
            models={
                **base_catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(context_window=65_536, max_questions=2),
            },
            providers={
                **base_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    candidates = [
        RecallCandidate(name, f"{name} desc", name) for name in ("alpha", "beta", "gamma", "delta")
    ]
    task = asyncio.create_task(
        recall_skills(
            [
                inbound_message(
                    content="Find the skill for this synthetic request.",
                    source="user",
                    inbound_id=1,
                    body_start=0,
                    times=InboundTimes(arrived_at=None, picked_up_at=_AT),
                )
            ],
            candidates,
            agent=fixture_slices({}, default_reader=defaults()),
            catalog=catalog,
            keys=inert_keys(catalog),
            agent_id=agent_uuid(600373),
            created_at=_AT,
            inputs=TimestampPolicy.off(),
        )
    )

    _ = await asyncio.wait_for(all_started.wait(), timeout=1.0)
    _ = task.cancel()
    with pytest.raises(asyncio.CancelledError):
        _ = await task

    assert sorted(cancelled_batches) == [["alpha", "beta"], ["gamma", "delta"]]


async def test_concurrent_decision_error_does_not_mask_runtime_error_and_preserves_cause() -> None:
    base_catalog = build_model_catalog(home=meiva_home())
    provider = base_catalog.decisions.provider_of(_DEFAULT_MODEL)
    assert provider is not None

    both_started = asyncio.Event()
    calls = 0
    decision_cause = httpx.ReadTimeout("provider timed out")
    runtime_cause = ValueError("unexpected corrupt payload")

    class _MixedFailureBinding:
        async def decide(self, state: str, questions: Mapping[str, Question]) -> DecisionResult:
            del state, questions
            nonlocal calls
            idx = calls
            calls += 1
            if idx == 0:
                _ = await asyncio.wait_for(both_started.wait(), timeout=1.0)
                raise DecisionRequestError("batch 1 timed out") from decision_cause
            both_started.set()
            await asyncio.sleep(0)
            raise RuntimeError("batch 2 internal bug") from runtime_cause

    binding = _MixedFailureBinding()

    def build(_ctx: DecisionBuildContext) -> DecisionBinding:
        return binding

    catalog = replace(
        base_catalog,
        decisions=replace(
            base_catalog.decisions,
            models={
                **base_catalog.decisions.models,
                _DEFAULT_MODEL: DecisionModelSpec(context_window=65_536, max_questions=2),
            },
            providers={
                **base_catalog.decisions.providers,
                provider.prefix: replace(provider, build=build),
            },
        ),
    )
    candidates = [
        RecallCandidate(name, f"{name} desc", name) for name in ("alpha", "beta", "gamma", "delta")
    ]

    with pytest.raises(ExceptionGroup) as excinfo:
        _ = await recall_skills(
            [
                inbound_message(
                    content="Find the skill for this synthetic request.",
                    source="user",
                    inbound_id=1,
                    body_start=0,
                    times=InboundTimes(arrived_at=None, picked_up_at=_AT),
                )
            ],
            candidates,
            agent=fixture_slices({}, default_reader=defaults()),
            catalog=catalog,
            keys=inert_keys(catalog),
            agent_id=agent_uuid(600373),
            created_at=_AT,
            inputs=TimestampPolicy.off(),
        )

    decision_errors, runtime_errors = excinfo.value.split(DecisionRequestError)
    assert decision_errors is not None
    assert runtime_errors is not None
    assert decision_errors.exceptions[0].__cause__ is decision_cause
    assert isinstance(runtime_errors.exceptions[0], RuntimeError)
    assert runtime_errors.exceptions[0].__cause__ is runtime_cause
