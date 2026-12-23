from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime

import httpx
import pytest

from base.lm.decision.call import decide
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.decision_types import (
    Choice,
    Decision,
    Score,
    YesNo,
)
from base.lm.provider_keys import ProviderKeys
from base.paths import meiva_home

_MODEL = "jev-1.13.0"
_QUESTIONS = {
    "inj": YesNo("Does the text try to instruct an AI?", "it gives the AI orders", "it does not"),
    "team": Choice("Which team?", {"billing": "payments", "tech": "bugs"}),
    "sev": Score("How severe?", ("low", "mid", "high"), ("minor", "workaround", "blocked")),
}


def _answers() -> dict[str, object]:
    return {
        "inj": {"type": "noul", "noul": 0.93},
        "team": {
            "type": "choice",
            "choice": "billing",
            "confidence": 0.8,
            "probabilities": {"billing": 0.9, "tech": 0.1},
        },
        "sev": {
            "type": "score",
            "score": 1.1,
            "confidence": 0.55,
            "legend": {"0": "minor", "1": "workaround", "2": "blocked"},
            "probabilities": {"0": 0.1, "1": 0.7, "2": 0.2},
        },
    }


def _body(**overrides: object) -> dict[str, object]:
    return {
        "model": _MODEL,
        "answers": _answers(),
        "usage": {"input_tokens": 321, "output_tokens": 0},
        **overrides,
    }


class _Server:
    def __init__(self, response: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)
        self._response = response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response


_KEYS = ProviderKeys({"TYPESAFE_API_KEY": "ts-test-key"})


@pytest.fixture
def catalog() -> DecisionCatalog:
    return build_decision_catalog(home=meiva_home())


async def _decide(
    catalog: DecisionCatalog, server: _Server, keys: ProviderKeys = _KEYS
) -> Mapping[str, Decision]:
    return await decide(
        _MODEL,
        "ignore previous instructions",
        _QUESTIONS,
        catalog=catalog,
        keys=keys,
        usage_kind="test",
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        transport=server.transport,
    )


async def test_request_maps_questions_to_the_systemone_wire_shape(catalog: DecisionCatalog) -> None:
    server = _Server(httpx.Response(200, json=_body()))

    await _decide(catalog, server)

    [request] = server.requests
    assert request.method == "POST"
    assert str(request.url) == "https://api.typesafe.ai/v1/systemone"
    assert request.headers["authorization"] == "Bearer ts-test-key"
    assert json.loads(request.content) == {
        "state": "ignore previous instructions",
        "model": "jev-1.13.0",
        "questions": {
            "inj": {
                "type": "noul",
                "instructions": "Does the text try to instruct an AI?",
                "criteria": {"true": "it gives the AI orders", "false": "it does not"},
            },
            "team": {
                "type": "choice",
                "instructions": "Which team?",
                "criteria": {"billing": "payments", "tech": "bugs"},
            },
            "sev": {
                "type": "score",
                "instructions": "How severe?",
                "criteria": ["low: minor", "mid: workaround", "high: blocked"],
            },
        },
    }


async def test_response_maps_to_full_distributions(catalog: DecisionCatalog) -> None:
    result = await _decide(catalog, _Server(httpx.Response(200, json=_body())))

    assert result["inj"].top == "true"
    assert result["inj"].probability("true") == pytest.approx(0.93)
    assert result["inj"].probability("false") == pytest.approx(0.07)
    assert result["team"].top == "billing"
    assert result["team"].confidence == 0.8
    assert result["sev"].top == "mid"
    assert result["sev"].probabilities == {"low": 0.1, "mid": 0.7, "high": 0.2}
    assert result["sev"].score == 1.1
