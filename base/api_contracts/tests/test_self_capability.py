from __future__ import annotations

import pytest
from pydantic import ValidationError

from base.api_contracts.host.capabilities.agent.self_capability import (
    AckInboxQuery,
    AskQuery,
    DisplayToUserQuery,
    GetInboxQuery,
    InboxMessageEvent,
    SetLabelQuery,
    SetStepsQuery,
)

_CALLER = "0190a000-0000-7000-8000-000000000001"


def test_self_queries_strictly_bound_caller_fields_and_arguments() -> None:
    for model, args in (
        (SetLabelQuery, {"label": "x"}),
        (GetInboxQuery, {"caller": _CALLER, "unread_only": "true"}),
        (AckInboxQuery, {"caller": _CALLER, "inbox_ids": [True]}),
        (DisplayToUserQuery, {"caller": _CALLER, "content": "   "}),
    ):
        with pytest.raises(ValidationError):
            _ = model.model_validate(args)


def test_ask_query_builds_the_canonical_nested_ask_batch() -> None:
    query = AskQuery.model_validate(
        {
            "caller": _CALLER,
            "operation_key": "ask-1",
            "questions": [
                {
                    "title": " Choose ",
                    "content": "body",
                    "type": "single_select",
                    "options": [{"id": " a ", "label": " A ", "description": " d "}],
                    "note_suggestion": " note ",
                },
                {"title": "Notes"},
            ],
        }
    )
    batch = query.batch()
    first, second = batch.questions
    assert first.title == "Choose" and first.content == "body"
    assert second.question.model_dump() == {"type": "text"}
    dumped = first.question.model_dump(mode="json")
    assert dumped["options"] == [{"id": "a", "label": "A", "description": "d"}]
    assert dumped["note_suggestion"] == "note"


def test_ask_item_rejects_incoherent_and_duplicate_options() -> None:
    for item in (
        {"title": "q", "options": [{"id": "a", "label": "A"}]},
        {"title": "q", "type": "multi_select"},
        {
            "title": "q",
            "type": "multi_select",
            "options": [{"id": "a", "label": "A"}, {"id": "a", "label": "B"}],
        },
    ):
        with pytest.raises(ValidationError):
            _ = AskQuery.model_validate({"caller": _CALLER, "questions": [item]})


def test_set_steps_query_enforces_goal_coherence_and_publishes_the_schema_rule() -> None:
    _ = SetStepsQuery.model_validate(
        {"caller": _CALLER, "goal": " Ship it ", "steps": [{"title": "t", "status": "pending"}]}
    )
    _ = SetStepsQuery.model_validate({"caller": _CALLER, "steps": []})
    invalid: list[dict[str, object]] = [
        {"caller": _CALLER, "steps": [{"title": "t", "status": "pending"}]},
        {"caller": _CALLER, "goal": "g", "steps": []},
        {"caller": _CALLER, "goal": "g", "steps": [{"title": "t", "status": "blocked"}]},
    ]
    for args in invalid:
        with pytest.raises(ValidationError):
            _ = SetStepsQuery.model_validate(args)


_VALID_EVENT = {
    "inbox_id": 7,
    "agent_uuid": "0190a000-0000-7000-8000-000000000001",
    "agent_alias": 305,
    "from_principal": "user",
    "from_alias": None,
    "content": "hello",
    "created_at": "2026-12-15T12:00:00Z",
    "delivery": "steer",
}


def test_inbox_message_event_rejects_missing_and_malformed_fields() -> None:
    event = InboxMessageEvent.model_validate(_VALID_EVENT)
    assert event.model_dump(mode="json") == _VALID_EVENT
    for field, value in (
        ("inbox_id", True),
        ("delivery", "later"),
        ("extra", True),
    ):
        with pytest.raises(ValidationError):
            _ = InboxMessageEvent.model_validate({**_VALID_EVENT, field: value})
