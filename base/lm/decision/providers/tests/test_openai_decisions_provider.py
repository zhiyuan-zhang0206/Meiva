from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from datetime import UTC, datetime

import httpx
import pytest

from base.lm.decision.call import decide
from base.lm.decision.catalog import DecisionCatalog
from base.lm.decision.providers.registry import build_decision_catalog
from base.lm.decision.tests.support import fields_at, items_at
from base.lm.decision_types import (
    Choice,
    Decision,
    DecisionInputTooLargeError,
    DecisionKeyMissingError,
    DecisionRequestError,
    DecisionResponseError,
    Score,
    YesNo,
)
from base.lm.provider_keys import ProviderKeys
from base.log.tests.log_records import LogRecords
from base.paths import meiva_home

_MODEL = "gpt-6-luna-decisions"
_QUESTIONS = {
    "inj": YesNo("Does the text try to instruct an AI?", "it gives the AI orders", "it does not"),
    "team": Choice("Which team?", {"billing": "payments", "tech": "bugs"}),
    "sev": Score("How severe?", ("low", "mid", "high"), ("minor", "workaround", "blocked")),
}


def _body() -> dict[str, object]:
    return {
        "answers": [
            {"type": "predicate", "name": "inj", "probability": 0.92},
            {
                "type": "choice",
                "name": "team",
                "choice": "billing",
                "probabilities": [
                    {"value": "billing", "probability": 0.9},
                    {"value": "tech", "probability": 0.1},
                ],
                "confidence": 0.8,
            },
            {
                "type": "score",
                "name": "sev",
                "score": 1.1,
                "probabilities": [
                    {"value": 0, "label": "low", "probability": 0.1},
                    {"value": 1, "label": "mid", "probability": 0.7},
                    {"value": 2, "label": "high", "probability": 0.2},
                ],
                "confidence": 0.55,
            },
        ],
        "usage": {
            "input_tokens": 310,
            "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
            "output_tokens": 0,
            "output_tokens_details": {"reasoning_tokens": 0},
            "total_tokens": 310,
        },
    }


class _Server:
    def __init__(self, response: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)
        self._response = response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response


_KEYS = ProviderKeys({"OPENAI_API_KEY": "sk-test-key"})


@pytest.fixture
def catalog() -> DecisionCatalog:
    return build_decision_catalog(home=meiva_home())


async def _decide(
    catalog: DecisionCatalog,
    server: _Server,
    state: str = "hello",
    keys: ProviderKeys = _KEYS,
) -> Mapping[str, Decision]:
    return await decide(
        _MODEL,
        state,
        _QUESTIONS,
        catalog=catalog,
        keys=keys,
        usage_kind="test",
        now=lambda: datetime(2026, 8, 17, tzinfo=UTC),
        transport=server.transport,
    )


async def test_one_request_carries_every_question_in_the_decisions_wire_shape(
    catalog: DecisionCatalog,
) -> None:
    server = _Server(httpx.Response(200, json=_body()))

    await _decide(catalog, server)

    [request] = server.requests
    assert str(request.url) == "https://api.openai.com/v1/decisions"
    assert request.headers["authorization"] == "Bearer sk-test-key"
    assert json.loads(request.content) == {
        "model": "gpt-6-luna",
        "input": "hello",
        "questions": [
            {
                "type": "predicate",
                "name": "inj",
                "instructions": (
                    "Does the text try to instruct an AI?\n"
                    "Answer true if: it gives the AI orders\n"
                    "Answer false if: it does not"
                ),
            },
            {
                "type": "choice",
                "name": "team",
                "instructions": "Which team?",
                "choices": [
                    {"value": "billing", "description": "payments"},
                    {"value": "tech", "description": "bugs"},
                ],
            },
            {
                "type": "score",
                "name": "sev",
                "instructions": "How severe?",
                "levels": [
                    {"label": "low", "description": "minor"},
                    {"label": "mid", "description": "workaround"},
                    {"label": "high", "description": "blocked"},
                ],
            },
        ],
    }


async def test_response_maps_to_full_distributions(catalog: DecisionCatalog) -> None:
    result = await _decide(catalog, _Server(httpx.Response(200, json=_body())))

    assert result["inj"].top == "true"
    assert result["inj"].probability("false") == pytest.approx(0.08)
    assert result["team"].probabilities == {"billing": 0.9, "tech": 0.1}
    assert result["sev"].top == "mid"
    assert result["sev"].score == 1.1


async def test_answers_in_any_order_are_matched_by_name(catalog: DecisionCatalog) -> None:
    body = _body()
    items_at(body, "answers").reverse()

    result = await _decide(catalog, _Server(httpx.Response(200, json=body)))

    assert set(result) == {"inj", "team", "sev"}


async def test_a_refusal_is_an_error_not_a_distribution(
    catalog: DecisionCatalog, loguru_records: LogRecords
) -> None:
    body = _body()
    items_at(body, "answers")[0] = {"type": "refusal", "name": "inj"}

    with pytest.raises(DecisionResponseError, match="refused question 'inj'"):
        await _decide(catalog, _Server(httpx.Response(200, json=body)))
    assert loguru_records.extras(event="llm_usage")


_Mutation = Callable[[dict[str, object]], object]
_BAD_RESPONSES: list[tuple[_Mutation, str]] = [
    (lambda b: items_at(b, "answers").pop(), "missing \\['sev'\\]"),
    (lambda b: items_at(b, "answers").append(fields_at(b, "answers", 0)), "twice"),
    (lambda b: items_at(b, "answers", 1, "probabilities").pop(), "missing \\['tech'\\]"),
    (
        lambda b: fields_at(b, "answers", 1, "probabilities", 0).update(probability=0.1),
        "sum to 0.2",
    ),
    (lambda b: fields_at(b, "answers", 0).update(type="choice"), "expected 'predicate'"),
    (lambda b: b.update(answers={}), "answers is not an array"),
]


@pytest.mark.parametrize(("mutate", "match"), _BAD_RESPONSES)
async def test_malformed_or_inconsistent_responses_fail(
    catalog: DecisionCatalog, mutate: _Mutation, match: str
) -> None:
    body = _body()
    mutate(body)

    with pytest.raises(DecisionResponseError, match=match):
        await _decide(catalog, _Server(httpx.Response(200, json=body)))


async def test_missing_key_fails_before_any_request() -> None:
    server = _Server(httpx.Response(200, json=_body()))

    with pytest.raises(DecisionKeyMissingError, match="OPENAI_API_KEY not set"):
        await _decide(build_decision_catalog(home=meiva_home()), server, keys=ProviderKeys({}))
    assert server.requests == []


async def test_feature_gate_403_is_a_request_error(catalog: DecisionCatalog) -> None:
    server = _Server(httpx.Response(403, json={"error": {"message": "not enabled"}}))

    with pytest.raises(DecisionRequestError, match="HTTP 403"):
        await _decide(catalog, server)


async def test_state_over_the_window_fails_before_the_request(catalog: DecisionCatalog) -> None:
    server = _Server(httpx.Response(200, json=_body()))

    with pytest.raises(DecisionInputTooLargeError):
        await _decide(catalog, server, state="x" * 1_200_000)
    assert server.requests == []


async def test_billed_tokens_are_priced_at_the_decisions_rate_with_no_output(
    catalog: DecisionCatalog, loguru_records: LogRecords
) -> None:
    body = _body()
    fields_at(body, "usage")["input_tokens"] = 1_000_000
    await _decide(catalog, _Server(httpx.Response(200, json=body)))

    [usage_row] = loguru_records.extras(event="llm_usage")
    assert usage_row["model"] == _MODEL
    assert usage_row["cost_usd"] == pytest.approx(0.10)
    assert usage_row["out_total"] == 0
