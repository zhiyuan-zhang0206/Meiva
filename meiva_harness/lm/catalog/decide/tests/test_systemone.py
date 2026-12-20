from __future__ import annotations

import math

import pytest

from base.lm.decision_types import Choice, DecisionResponseError, Question, Score, YesNo
from meiva_harness.lm.catalog.decide import systemone

_QUESTIONS: dict[str, Question] = {
    "flag": YesNo("Is it urgent?", "needs action now", "can wait"),
    "route": Choice("Which queue?", {"billing": "payments", "support": "bugs"}),
    "sev": Score("How bad?", ("low", "mid", "high"), ("minor", "degraded", "outage")),
}


def test_request_payload_encodes_all_three_question_types() -> None:
    payload = systemone.request_payload("d1.2-ultra", "invoice error", _QUESTIONS)

    assert payload == {
        "state": "invoice error",
        "model": "d1.2-ultra",
        "questions": {
            "flag": {
                "type": "noul",
                "instructions": "Is it urgent?",
                "criteria": {"true": "needs action now", "false": "can wait"},
            },
            "route": {
                "type": "choice",
                "instructions": "Which queue?",
                "criteria": {"billing": "payments", "support": "bugs"},
            },
            "sev": {
                "type": "score",
                "instructions": "How bad?",
                "criteria": ["low: minor", "mid: degraded", "high: outage"],
            },
        },
    }


def test_parse_answers_handles_standard_and_vendor_extension_fields() -> None:
    body: dict[str, object] = {
        "answers": {
            "flag": {"type": "noul", "noul": 0.91, "confidence": 0.91},
            "route": {
                "type": "choice",
                "choice": "billing",
                "confidence": 0.85,
                "probabilities": {"billing": 0.92, "support": 0.08},
            },
            "sev": {
                "type": "score",
                "score": 1.2,
                "confidence": 0.6,
                "legend": ["low: minor", "mid: degraded", "high: outage"],
                "probabilities": {"0": 0.1, "1": 0.6, "2": 0.3},
            },
        }
    }

    decisions = systemone.parse_answers(body, _QUESTIONS)

    assert decisions["flag"].top == "true"
    assert decisions["flag"].confidence is None
    assert decisions["flag"].probabilities["true"] == pytest.approx(0.91)
    assert decisions["flag"].probabilities["false"] == pytest.approx(0.09)
    assert decisions["route"].top == "billing"
    assert decisions["route"].confidence == 0.85
    assert decisions["sev"].top == "mid"
    assert decisions["sev"].probabilities == {"low": 0.1, "mid": 0.6, "high": 0.3}
    assert decisions["sev"].score == 1.2


@pytest.mark.parametrize(
    "usage",
    [None, {}, {"input_tokens": -1}, {"input_tokens": True}, {"input_tokens": "12"}],
)
def test_input_tokens_rejects_missing_or_invalid_counts(usage: object) -> None:
    with pytest.raises(DecisionResponseError, match=r"usage\.input_tokens"):
        systemone.input_tokens({"usage": usage})


def test_input_tokens_reads_non_negative_int() -> None:
    assert systemone.input_tokens({"usage": {"input_tokens": 0, "output_tokens": 3}}) == 0
    assert systemone.input_tokens({"usage": {"input_tokens": 412, "output_tokens": 0}}) == 412


def test_parse_answers_rejects_non_finite_numbers_and_bad_score_levels() -> None:
    with pytest.raises(DecisionResponseError, match="not finite"):
        systemone.parse_answers(
            {"answers": {"flag": {"type": "noul", "noul": math.nan}}},
            {"flag": _QUESTIONS["flag"]},
        )
    with pytest.raises(DecisionResponseError, match="outside the 3 levels"):
        systemone.parse_answers(
            {
                "answers": {
                    "sev": {
                        "type": "score",
                        "score": 1.0,
                        "confidence": 0.5,
                        "probabilities": {"5": 1.0},
                    }
                }
            },
            {"sev": _QUESTIONS["sev"]},
        )
