"""How a judge splits its questions over requests."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.decision_types import DecisionRequestError, YesNo
from base.lm.provider_keys import ProviderKeys
from meiva_meta_harness.agent_host.invocation.composer.judge import Judge
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT

_MODEL = "gemini-decision-2"


def _judge(home: Path, transport: httpx.MockTransport) -> Judge:
    catalog = build_decision_catalog(home=home)
    keys = ProviderKeys({"GEMINI_API_KEY": "fixture-key"})
    now = datetime(2026, 12, 23, tzinfo=UTC)
    return Judge(_MODEL, catalog.models[_MODEL], catalog, keys, AGENT, transport, now)


def _batches(*names: str) -> list[dict[str, YesNo]]:
    return [{name: YesNo(f"Is {name} useful?", "Yes", "No")} for name in names]


def _question(request: httpx.Request) -> str:
    body = object_of(json.loads, request.content)
    assert is_object_dict(body) and is_object_dict(body["questions"])
    [question] = body["questions"].values()
    assert is_object_dict(question)
    return str(question["instructions"])


async def test_batches_are_asked_at_the_same_time_and_answered_together(tmp_path: Path) -> None:
    all_asked = asyncio.Barrier(3)

    async def answer(request: httpx.Request) -> httpx.Response:
        _ = await all_asked.wait()
        score = 0.9 if "beta" in _question(request) else 0.1
        answers = {"q0": {"type": "noul", "noul": score}}
        return httpx.Response(200, json={"answers": answers, "usage": {"total_input_tokens": 1}})

    judge = _judge(tmp_path, httpx.MockTransport(answer))
    scores = await judge.probabilities(
        "state", _batches("alpha", "beta", "gamma"), purpose="skill_recall", deadline=5
    )
    assert scores == pytest.approx({"alpha": 0.1, "beta": 0.9, "gamma": 0.1})


async def test_a_failing_batch_cancels_the_others(tmp_path: Path) -> None:
    waiting, cancelled = asyncio.Event(), asyncio.Event()

    async def answer(request: httpx.Request) -> httpx.Response:
        if "alpha" in _question(request):
            _ = await waiting.wait()
            return httpx.Response(500)
        waiting.set()
        try:
            return await asyncio.Future[httpx.Response]()
        except asyncio.CancelledError:
            cancelled.set()
            raise

    judge = _judge(tmp_path, httpx.MockTransport(answer))
    with pytest.RaisesGroup(DecisionRequestError):
        _ = await judge.probabilities(
            "state", _batches("alpha", "beta"), purpose="skill_recall", deadline=5
        )
    assert cancelled.is_set()
