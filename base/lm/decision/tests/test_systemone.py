from __future__ import annotations

import math

import pytest

from base.lm.decision import systemone
from base.lm.decision_types import Choice, DecisionResponseError, Question, Score, YesNo

_QUESTIONS: dict[str, Question] = {
    "flag": YesNo("Is it urgent?", "needs action now", "can wait"),
    "route": Choice("Which queue?", {"billing": "payments", "support": "bugs"}),
    "sev": Score("How bad?", ("low", "mid", "high"), ("minor", "degraded", "outage")),
}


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
