"""Strict self/UI capability query contracts fail fast at the MCP boundary."""

from __future__ import annotations

import pytest
from pydantic import BaseModel, ValidationError

from base.api_contracts.host.self_capability import (
    AckInboxQuery,
    AskQuery,
    CloseQuestionQuery,
    DisplayToUserQuery,
    GetInboxQuery,
    ListOpenQuestionsQuery,
    RegisterAgentQuery,
    SetLabelQuery,
    SetStepsQuery,
)

from .service_fixture import ROOT

_CASES: list[tuple[type[BaseModel], dict[str, object]]] = [
    (RegisterAgentQuery, {}),
    (RegisterAgentQuery, {"label": "   "}),
    (RegisterAgentQuery, {"label": "x", "extra": True}),
    (SetLabelQuery, {}),
    (SetLabelQuery, {"caller": ROOT}),
    (SetLabelQuery, {"caller": "", "label": "x"}),
    (SetLabelQuery, {"caller": ROOT, "label": 1}),
    (SetLabelQuery, {"caller": ROOT, "label": "x", "extra": True}),
    (GetInboxQuery, {}),
    (GetInboxQuery, {"caller": ROOT, "unread_only": "true"}),
    (GetInboxQuery, {"caller": ROOT, "after_id": True}),
    (GetInboxQuery, {"caller": ROOT, "limit": 0.5}),
    (GetInboxQuery, {"caller": ROOT, "extra": True}),
    (AckInboxQuery, {}),
    (AckInboxQuery, {"caller": ROOT, "inbox_ids": [True]}),
    (AckInboxQuery, {"caller": ROOT, "inbox_ids": "1"}),
    (AckInboxQuery, {"caller": ROOT, "inbox_ids": [1], "extra": True}),
    (DisplayToUserQuery, {}),
    (DisplayToUserQuery, {"caller": ROOT, "content": "   "}),
    (DisplayToUserQuery, {"caller": ROOT, "content": "hi", "suggestions": [1]}),
    (DisplayToUserQuery, {"caller": ROOT, "content": "hi", "inbox_id": True}),
    (DisplayToUserQuery, {"caller": ROOT, "content": "hi", "extra": True}),
    (AskQuery, {}),
    (AskQuery, {"caller": ROOT, "questions": []}),
    (AskQuery, {"caller": ROOT, "questions": [{"title": "   "}]}),
    (AskQuery, {"caller": ROOT, "questions": [{"title": "q", "extra": True}]}),
    (AskQuery, {"caller": ROOT, "questions": [{"title": "q", "type": "bogus"}]}),
    (
        AskQuery,
        {"caller": ROOT, "questions": [{"title": "q", "options": [{"id": "a", "label": "A"}]}]},
    ),
    (AskQuery, {"caller": ROOT, "questions": [{"title": "q", "type": "single_select"}]}),
    (
        AskQuery,
        {"caller": ROOT, "questions": [{"title": "q", "type": "single_select", "options": []}]},
    ),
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
    (
        AskQuery,
        {
            "caller": ROOT,
            "questions": [
                {
                    "title": "q",
                    "type": "multi_select",
                    "options": [{"id": "a", "label": "A", "extra": True}],
                }
            ],
        },
    ),
    (CloseQuestionQuery, {}),
    (CloseQuestionQuery, {"caller": ROOT, "question_id": True}),
    (CloseQuestionQuery, {"caller": ROOT, "question_id": "1"}),
    (CloseQuestionQuery, {"caller": ROOT, "question_id": 1, "extra": True}),
    (ListOpenQuestionsQuery, {}),
    (ListOpenQuestionsQuery, {"caller": ROOT, "extra": True}),
    (SetStepsQuery, {}),
    (SetStepsQuery, {"caller": ROOT, "steps": "not-a-list"}),
    (SetStepsQuery, {"caller": ROOT, "steps": []}),
    (SetStepsQuery, {"caller": ROOT, "steps": [{"title": "t", "status": "pending"}]}),
    (SetStepsQuery, {"caller": ROOT, "goal": "g", "steps": []}),
    (
        SetStepsQuery,
        {"caller": ROOT, "goal": "g", "steps": [{"title": "t", "status": "blocked"}]},
    ),
    (SetStepsQuery, {"caller": ROOT, "steps": [], "extra": True}),
]


@pytest.mark.parametrize(("model", "args"), _CASES)
def test_self_mcp_queries_fail_fast_on_invalid_arguments(
    model: type[BaseModel], args: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        _ = model.model_validate(args)
