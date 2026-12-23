# meiva:note
# Provider wire/auth/error contracts, and Skill Recall's questions over GeminiServer.
# meiva:link base/lm/decision/docs/decision-models.md

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TypedDict

import httpx
import pytest

from base.agents.prompt.recall.skill_questions import (
    RecallCandidate,
    pick_skills,
    skill_questions,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.decision.call import decide, validate_decisions
from base.lm.decision.providers.google.provider import (
    DECISION_PROVIDER,
    MODEL,
    GeminiDecisionBinding,
)
from base.lm.decision_types import (
    Choice,
    DecisionBuildContext,
    DecisionRequestError,
    DecisionResponseError,
    Score,
    YesNo,
)
from base.lm.provider_keys import ProviderKeys
from meiva_harness.lm.catalog import ModelCatalog
from meiva_harness.lm.providers.google.tests.gemini_server import GeminiServer
from meiva_harness.lm.tests.packages.model_catalog import inert_keys

QUESTIONS = {
    "blue": YesNo("Is the parcel blue?", "Blue", "Not blue"),
    "color": Choice("Color?", {"blue": "Blue", "red": "Red"}),
    "clean": Score("Clean?", ("dirty", "clean"), ("Dirty", "Clean")),
}


class WireResponse(TypedDict):
    answers: dict[str, dict[str, object]]
    usage: dict[str, int]


def response() -> WireResponse:
    raw = object_of(
        json.loads, Path(__file__).with_name("decision_response.json").read_text(encoding="utf-8")
    )
    assert is_object_dict(raw)
    raw_answers = raw["answers"]
    raw_usage = raw["usage"]
    assert is_object_dict(raw_answers) and is_object_dict(raw_usage)
    answers: dict[str, dict[str, object]] = {}
    for key, val in raw_answers.items():
        assert is_object_dict(val)
        answers[key] = dict(val)
    usage = {key: val for key, val in raw_usage.items() if isinstance(val, int)}
    return {"answers": answers, "usage": usage}


def binding(
    handler: Callable[[httpx.Request], httpx.Response], *, model: str = MODEL
) -> GeminiDecisionBinding:
    return GeminiDecisionBinding(
        DecisionBuildContext(
            model=model,
            spec=DECISION_PROVIDER.models[model],
            timeout=1,
            keys=ProviderKeys({"GEMINI_API_KEY": "test-key"}),
            transport=httpx.MockTransport(handler),
        )
    )


async def test_native_schema_auth_and_all_question_types() -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        assert str(request.url) == "https://generativelanguage.googleapis.com/v1beta/decisions"
        assert request.headers["x-goog-api-key"] == "test-key"
        assert "authorization" not in request.headers
        body = object_of(json.loads, request.content)
        assert body == {
            "model": MODEL,
            "input": [{"type": "text", "text": "A blue parcel."}],
            "questions": {
                "q0": {
                    "type": "noul",
                    "instructions": "Is the parcel blue?",
                    "criteria": {"true_description": "Blue", "false_description": "Not blue"},
                },
                "q1": {
                    "type": "choice",
                    "instructions": "Color?",
                    "criteria": {"blue": "Blue", "red": "Red"},
                },
                "q2": {
                    "type": "score",
                    "instructions": "Clean?",
                    "criteria": ["dirty: Dirty", "clean: Clean"],
                },
            },
        }
        return httpx.Response(200, json=response())

    result = await binding(handle).decide("A blue parcel.", QUESTIONS)
    validate_decisions(QUESTIONS, result.decisions)
    assert len(calls) == 1
    assert result.input_tokens == 200
    assert list(result.decisions) == ["blue", "color", "clean"]
    assert result.decisions["blue"].probability("true") > 0.9
    assert result.decisions["color"].top == "blue"
    assert result.decisions["clean"].top == "clean"
    score = result.decisions["clean"].score
    assert score is not None and score > 0.8


@pytest.mark.parametrize(
    ("kind", "expected_fragment"),
    [
        ("missing", "'blue' (wire 'q0')"),
        ("out_of_range", "blue"),
    ],
)
async def test_bad_answers_fail_without_losing_billed_input(
    kind: str, expected_fragment: str
) -> None:
    body = response()
    if kind == "missing":
        del body["answers"]["q0"]
    else:
        body["answers"]["q0"]["noul"] = 2
    try:
        result = await binding(lambda _: httpx.Response(200, json=body)).decide("text", QUESTIONS)
    except DecisionResponseError as exc:
        assert exc.input_tokens == 200
        assert expected_fragment in str(exc)
    else:
        with pytest.raises(DecisionResponseError, match=re.escape(expected_fragment)):
            validate_decisions(QUESTIONS, result.decisions)


async def test_blank_question_id_fails_before_request() -> None:
    blank_id = "   "

    def unexpected(_: httpx.Request) -> httpx.Response:
        raise AssertionError("network was called")

    with pytest.raises(ValueError, match="non-empty"):
        await binding(unexpected).decide("text", {blank_id: QUESTIONS["blue"]})


async def test_error_status_is_not_retried_or_parsed_as_a_decision() -> None:
    calls: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(401, json={"error": "denied"})

    with pytest.raises(DecisionRequestError, match="HTTP 401"):
        await binding(handle).decide("text", QUESTIONS)
    assert len(calls) == 1


async def test_skill_questions_score_colon_and_long_subskills_over_gemini_server(
    model_catalog: ModelCatalog, gemini_server: GeminiServer
) -> None:
    long_identifier = (
        "meiva-serious-research:practices:reproducible-measurement-and-ablation-control-playbook"
    )
    assert len(long_identifier) > 64
    scores = {"meiva-guide:mcp": 0.91, "rss-pack:rss": 0.05, long_identifier: 0.84}
    questions = skill_questions(
        [RecallCandidate(identifier, "Fixture skill.", identifier) for identifier in scores]
    )
    gemini_server.answer_decisions(
        {
            f"q{index}": {"type": "noul", "noul": score, "confidence": max(score, 1 - score)}
            for index, score in enumerate(scores.values())
        },
        input_tokens=190,
    )

    decisions = await decide(
        MODEL,
        "Configure an MCP server and verify the ablation measurement setup.",
        questions,
        catalog=model_catalog.decisions,
        keys=inert_keys(model_catalog),
        usage_kind="skill_recall",
        timeout=2,
        transport=gemini_server.transport(),
        now=lambda: datetime(2026, 11, 16, tzinfo=UTC),
    )

    found = {key: decision.probability("true") for key, decision in decisions.items()}
    assert found == pytest.approx(scores)
    assert pick_skills(found, threshold=0.3, limit=8) == ["meiva-guide:mcp", long_identifier]
    [received] = gemini_server.received
    assert received.path == "/v1beta/decisions"
    wire_questions = received.body["questions"]
    assert is_object_dict(wire_questions)
    assert list(wire_questions) == ["q0", "q1", "q2"]
