"""Strict self/UI capability query contracts fail fast at the MCP boundary."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from base.api_contracts.host.capabilities.agent.self_capability import (
    AckInboxQuery,
    AskQuery,
    CloseQuestionQuery,
    DisplayToUserQuery,
    GetInboxQuery,
    ListOpenQuestionsQuery,
    SetLabelQuery,
    SetStepsQuery,
)

from .service_fixture import ROOT

_CASES: list[tuple[type[BaseModel], dict[str, object]]] = [
    (SetLabelQuery, {"caller": ROOT}),
    (SetLabelQuery, {"caller": "", "label": "x"}),
    (SetLabelQuery, {"caller": ROOT, "label": "x", "extra": True}),
    (GetInboxQuery, {"caller": ROOT, "unread_only": "true"}),
    (AckInboxQuery, {"caller": ROOT, "inbox_ids": [True]}),
    (DisplayToUserQuery, {"caller": ROOT, "content": "   "}),
    (AskQuery, {"caller": ROOT, "questions": []}),
    (AskQuery, {"caller": ROOT, "questions": [{"title": "q", "type": "single_select"}]}),
    (
        AskQuery,
        {
            "caller": ROOT,
            "questions": [
                {
                    "title": "q",
                    "type": "single_select",
                    "options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}],
                }
            ],
        },
    ),
    (CloseQuestionQuery, {"caller": ROOT, "question_id": "1"}),
    (ListOpenQuestionsQuery, {}),
    (SetStepsQuery, {"caller": ROOT, "goal": "g", "steps": []}),
    (SetStepsQuery, {"caller": ROOT, "goal": "g", "steps": [{"title": "t", "status": "blocked"}]}),
]


@pytest.mark.parametrize(("model", "args"), _CASES)
def test_self_mcp_queries_fail_fast_on_invalid_arguments(
    model: type[BaseModel], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)
