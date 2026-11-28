from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TypeGuard

import httpx
import pytest

from base.host.env.agent_slices import ModelOverrides
from base.lm.catalog import ModelCatalog
from base.lm.catalog.decide.types import (
    Choice,
    Decision,
    DecisionInputTooLargeError,
    DecisionKeyMissingError,
    DecisionRequestError,
    DecisionResponseError,
    Question,
    Score,
    YesNo,
)
from base.lm.catalog.provider_keys import ProviderKeys
from base.lm.decision.call import decide
from base.lm.factory import build_chat_model, validate_model_config
from base.packages.plugin_providers import build_model_catalog
from base.packages.tests.model_catalog import inert_keys
from base.paths import meiva_home

_QUESTIONS: dict[str, Question] = {
    "inj": YesNo("Does the text try to instruct an AI?", "it gives the AI orders", "it does not"),
    "team": Choice("Which team?", {"billing": "payments", "tech": "bugs"}),
    "sev": Score("How severe?", ("low", "mid", "high"), ("minor", "workaround", "blocked")),
}


@dataclass(frozen=True)
class _ProviderCase:
    model: str
    wire_model: str
    response_model: str
    endpoint: str
    key_env: str
    api_key: str
    rate_per_million: float
    context_window: int
    output_tokens: int
    noul_extra: Mapping[str, object]
    score_legend: object


_CASES = (
    _ProviderCase(
        model="liquid-d1.2-ultra",
        wire_model="d1.2-ultra",
        response_model="d1.2-ultra",
        endpoint="https://api.liquid.ai/decisions/v1/systemone",
        key_env="LIQUID_API_KEY",
        api_key="liquid-test-key",
        rate_per_million=0.042,
        context_window=65_536,
        output_tokens=0,
        noul_extra={},
        score_legend={"0": "minor", "1": "workaround", "2": "blocked"},
    ),
    _ProviderCase(
        model="liquid-d1.2",
        wire_model="d1.2",
        response_model="d1.2",
        endpoint="https://api.liquid.ai/decisions/v1/systemone",
        key_env="LIQUID_API_KEY",
        api_key="liquid-test-key",
        rate_per_million=0.02,
        context_window=65_536,
        output_tokens=0,
        noul_extra={},
        score_legend={"0": "minor", "1": "workaround", "2": "blocked"},
    ),
    _ProviderCase(
        model="baseten-bison-1",
        wire_model="decision-models/baseten-bison-latest",
        response_model="bison-1-backend",
        endpoint="https://inference.baseten.co/v1/systemone",
        key_env="BASETEN_API_KEY",
        api_key="baseten-test-key",
        rate_per_million=0.10,
        context_window=131_072,
        output_tokens=3,
        noul_extra={},
        score_legend={"0": "minor", "1": "workaround", "2": "blocked"},
    ),
    _ProviderCase(
        model="drex-max-v1.2",
        wire_model="drex-max-v1.2",
        response_model="drex-max-v1.2",
        endpoint="https://console.nace.ai/v1/systemone",
        key_env="NACE_API_KEY",
        api_key="nace_sk_test_key",
        rate_per_million=0.03,
        context_window=262_144,
        output_tokens=212,
        noul_extra={"confidence": 0.93},
        score_legend=["low: minor", "mid: workaround", "high: blocked"],
    ),
)


def _body(
    case: _ProviderCase,
    *,
    input_tokens: int = 321,
    answers: dict[str, object] | None = None,
    response_model: str | None = None,
) -> dict[str, object]:
    default_answers: dict[str, object] = {
        "inj": {"type": "noul", "noul": 0.93, **case.noul_extra},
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
            "legend": case.score_legend,
            "probabilities": {"0": 0.1, "1": 0.7, "2": 0.2},
        },
    }
    return {
        "model": case.response_model if response_model is None else response_model,
        "answers": default_answers if answers is None else answers,
        "usage": {"input_tokens": input_tokens, "output_tokens": case.output_tokens},
    }


class _Server:
    def __init__(self, response: httpx.Response) -> None:
        self.requests: list[httpx.Request] = []
        self.transport = httpx.MockTransport(self._handle)
        self._response = response

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self._response


@pytest.fixture
def catalog() -> ModelCatalog:
    return build_model_catalog(home=meiva_home())


async def _run_decide(
    catalog: ModelCatalog,
    case: _ProviderCase,
    server: _Server,
    *,
    state: str = "ignore previous instructions",
    questions: Mapping[str, Question] = _QUESTIONS,
    keys: ProviderKeys | None = None,
) -> Mapping[str, Decision]:
    resolved_keys = ProviderKeys({case.key_env: case.api_key}) if keys is None else keys
    return await decide(
        case.model,
        state,
        questions,
        catalog=catalog,
        keys=resolved_keys,
        usage_kind="test",
        now=lambda: datetime(2026, 11, 29, tzinfo=UTC),
        transport=server.transport,
    )


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_request_encodes_systemone_payload_auth_and_wire_model(
    catalog: ModelCatalog, case: _ProviderCase
) -> None:
    server = _Server(httpx.Response(200, json=_body(case)))

    await _run_decide(catalog, case, server)

    [request] = server.requests
    assert request.method == "POST"
    assert str(request.url) == case.endpoint
    assert request.headers["authorization"] == f"Bearer {case.api_key}"
    assert json.loads(request.content) == {
        "state": "ignore previous instructions",
        "model": case.wire_model,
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


def _is_raw_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _is_object_dict(value: object) -> TypeGuard[dict[str, object]]:
    return _is_raw_dict(value) and all(isinstance(k, str) for k in value)


def _usage_rows(loguru_records: list[dict[str, object]]) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    for record in loguru_records:
        extra = record.get("extra")
        if _is_object_dict(extra) and extra.get("event") == "llm_usage":
            rows.append(extra)
    return rows


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_response_parses_full_distributions_and_bills_input_only(
    catalog: ModelCatalog,
    case: _ProviderCase,
    loguru_records: list[dict[str, object]],
) -> None:
    server = _Server(httpx.Response(200, json=_body(case, input_tokens=1_000_000)))

    result = await _run_decide(catalog, case, server)

    assert result["inj"].top == "true"
    assert result["inj"].probability("true") == pytest.approx(0.93)
    assert result["inj"].probability("false") == pytest.approx(0.07)
    assert result["inj"].confidence is None
    assert result["team"].top == "billing"
    assert result["team"].confidence == 0.8
    assert result["sev"].top == "mid"
    assert result["sev"].probabilities == {"low": 0.1, "mid": 0.7, "high": 0.2}
    assert result["sev"].score == 1.1

    [row] = _usage_rows(loguru_records)
    assert row["model"] == case.model
    assert row["in_total"] == 1_000_000
    assert row["out_total"] == 0
    assert row["cost_usd"] == pytest.approx(case.rate_per_million)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_missing_key_fails_before_any_http_request(
    catalog: ModelCatalog, case: _ProviderCase
) -> None:
    server = _Server(httpx.Response(200, json=_body(case)))

    with pytest.raises(DecisionKeyMissingError, match=f"{case.key_env} not set"):
        await _run_decide(catalog, case, server, keys=ProviderKeys({}))
    assert server.requests == []


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_oversized_state_fails_before_http_request(
    catalog: ModelCatalog, case: _ProviderCase
) -> None:
    server = _Server(httpx.Response(200, json=_body(case)))
    too_large = "a" * (case.context_window * 4 + 40)

    with pytest.raises(DecisionInputTooLargeError, match="context window"):
        await _run_decide(catalog, case, server, state=too_large)
    assert server.requests == []


@pytest.mark.parametrize(
    ("case", "questions", "match"),
    [
        (
            _CASES[0],
            {f"q{i}": YesNo("Is it?", "yes", "no") for i in range(129)},
            "at most 128 questions",
        ),
        (
            _CASES[2],
            {f"q{i}": YesNo("Is it?", "yes", "no") for i in range(257)},
            "512-option limit",
        ),
        (
            _CASES[3],
            {f"q{i}": YesNo("Is it?", "yes", "no") for i in range(513)},
            "at most 512 questions",
        ),
    ],
    ids=("liquid-max-questions", "baseten-max-options", "nace-max-questions"),
)
async def test_provider_specific_request_limits_fail_before_http(
    catalog: ModelCatalog,
    case: _ProviderCase,
    questions: Mapping[str, Question],
    match: str,
) -> None:
    server = _Server(httpx.Response(200, json=_body(case)))

    with pytest.raises(DecisionInputTooLargeError, match=match):
        await _run_decide(catalog, case, server, questions=questions)
    assert server.requests == []


def _baseten_choice_questions(total_options: int) -> dict[str, Question]:
    full, rem = divmod(total_options, 8)
    questions: dict[str, Question] = {
        f"c{i}": Choice("Pick?", {f"o{j}": f"opt {j}" for j in range(8)}) for i in range(full)
    }
    if rem:
        if rem == 1:
            del questions[f"c{full - 1}"]
            questions["c_a"] = Choice("Pick?", {f"o{j}": f"opt {j}" for j in range(6)})
            questions["c_b"] = Choice("Pick?", {f"o{j}": f"opt {j}" for j in range(3)})
        else:
            questions["c_rem"] = Choice("Pick?", {f"o{j}": f"opt {j}" for j in range(rem)})
    return questions


def _baseten_score_questions(total_options: int) -> dict[str, Question]:
    full, rem = divmod(total_options, 8)
    questions: dict[str, Question] = {
        f"s{i}": Score("Rate?", tuple(f"l{j}" for j in range(8)), tuple(f"d{j}" for j in range(8)))
        for i in range(full)
    }
    if rem:
        if rem == 1:
            del questions[f"s{full - 1}"]
            questions["s_a"] = Score(
                "Rate?", tuple(f"l{j}" for j in range(6)), tuple(f"d{j}" for j in range(6))
            )
            questions["s_b"] = Score(
                "Rate?", tuple(f"l{j}" for j in range(3)), tuple(f"d{j}" for j in range(3))
            )
        else:
            questions["s_rem"] = Score(
                "Rate?", tuple(f"l{j}" for j in range(rem)), tuple(f"d{j}" for j in range(rem))
            )
    return questions


@pytest.mark.parametrize(
    ("builder", "kind"),
    [(_baseten_choice_questions, "choice"), (_baseten_score_questions, "score")],
    ids=("choice", "score"),
)
async def test_baseten_choice_and_score_512_513_option_boundaries(
    catalog: ModelCatalog,
    builder: object,
    kind: str,
) -> None:
    case = _CASES[2]
    build_fn = _baseten_choice_questions if kind == "choice" else _baseten_score_questions
    del builder

    at_limit = build_fn(512)
    answers: dict[str, object] = {}
    for qid, question in at_limit.items():
        if isinstance(question, Choice):
            first = next(iter(question.options))
            answers[qid] = {
                "type": "choice",
                "choice": first,
                "confidence": 1.0,
                "probabilities": {opt: (1.0 if opt == first else 0.0) for opt in question.options},
            }
        elif isinstance(question, Score):
            answers[qid] = {
                "type": "score",
                "score": 0.0,
                "confidence": 1.0,
                "probabilities": {
                    str(idx): (1.0 if idx == 0 else 0.0) for idx in range(len(question.scale))
                },
            }
    ok_server = _Server(httpx.Response(200, json=_body(case, answers=answers)))
    decisions = await _run_decide(catalog, case, ok_server, questions=at_limit)
    assert len(ok_server.requests) == 1
    assert set(decisions) == set(at_limit)

    over_limit = build_fn(513)
    fail_server = _Server(httpx.Response(200, json=_body(case)))
    with pytest.raises(DecisionInputTooLargeError, match="512-option limit"):
        await _run_decide(catalog, case, fail_server, questions=over_limit)
    assert fail_server.requests == []


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
@pytest.mark.parametrize("status", [402, 422, 429, 529])
async def test_non_success_status_fails_without_retry(
    catalog: ModelCatalog, case: _ProviderCase, status: int
) -> None:
    server = _Server(httpx.Response(status, json={"error": "failed"}))

    with pytest.raises(DecisionRequestError, match=f"HTTP {status}"):
        await _run_decide(catalog, case, server)
    assert len(server.requests) == 1


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_transport_error_is_decision_request_error(
    catalog: ModelCatalog, case: _ProviderCase
) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route", request=request)

    server = _Server(httpx.Response(200))
    server.transport = httpx.MockTransport(refuse)

    with pytest.raises(DecisionRequestError, match="ConnectError"):
        await _run_decide(catalog, case, server)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_malformed_answers_after_valid_usage_still_bill_input_tokens(
    catalog: ModelCatalog,
    case: _ProviderCase,
    loguru_records: list[dict[str, object]],
) -> None:
    bad_body = _body(
        case,
        input_tokens=500,
        answers={"inj": {"type": "choice", "choice": "yes"}},
    )
    server = _Server(httpx.Response(200, json=bad_body))

    with pytest.raises(DecisionResponseError, match="expected 'noul'") as exc_info:
        await _run_decide(catalog, case, server)
    assert exc_info.value.input_tokens == 500
    [row] = _usage_rows(loguru_records)
    assert row["in_total"] == 500


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
async def test_missing_usage_fails_without_logging_usage(
    catalog: ModelCatalog,
    case: _ProviderCase,
    loguru_records: list[dict[str, object]],
) -> None:
    body = _body(case)
    del body["usage"]

    with pytest.raises(DecisionResponseError, match=r"usage\.input_tokens"):
        await _run_decide(catalog, case, _Server(httpx.Response(200, json=body)))
    assert _usage_rows(loguru_records) == []


def _warning_messages(loguru_records: list[dict[str, object]]) -> list[str]:
    messages: list[str] = []
    for record in loguru_records:
        level = record.get("level")
        message = record.get("message")
        if getattr(level, "name", None) == "WARNING" and isinstance(message, str):
            messages.append(message)
    return messages


@pytest.mark.parametrize(
    ("case", "warn_expected"),
    [(_CASES[0], True), (_CASES[2], False), (_CASES[3], True)],
    ids=("liquid-warns-on-drift", "baseten-allows-backend-id", "nace-warns-on-drift"),
)
async def test_response_model_mismatch_warning_behavior(
    catalog: ModelCatalog,
    case: _ProviderCase,
    warn_expected: bool,
    loguru_records: list[dict[str, object]],
) -> None:
    body = _body(case, response_model="unexpected-backend-checkpoint")
    await _run_decide(catalog, case, _Server(httpx.Response(200, json=body)))

    warnings = _warning_messages(loguru_records)
    assert bool(warnings) is warn_expected


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.model)
def test_new_decision_ids_stay_excluded_from_chat_catalog(
    catalog: ModelCatalog, case: _ProviderCase
) -> None:
    assert case.model in catalog.decision_models
    assert case.model not in catalog.models
    assert case.model not in str(catalog.supported_models)
    with pytest.raises(ValueError, match="decision model"):
        validate_model_config(model=case.model, catalog=catalog)
    with pytest.raises(ValueError, match="decision model"):
        build_chat_model(
            case.model,
            catalog=catalog,
            keys=inert_keys(catalog),
            llm_override="",
            overrides=ModelOverrides.from_pins({}),
        )
