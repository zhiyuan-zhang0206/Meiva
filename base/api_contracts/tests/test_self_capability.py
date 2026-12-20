from __future__ import annotations

import pytest
from pydantic import TypeAdapter, ValidationError

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.host.self_capability import (
    INBOX_MESSAGE_RECEIVED_EVENT_NAME,
    AckInboxQuery,
    AskQuery,
    AskQuestionsResult,
    ClientInboxMessage,
    CloseQuestionResult,
    DisplayToUserQuery,
    DisplayToUserResult,
    GetInboxQuery,
    HostInboxMessage,
    InboxAckResult,
    InboxMessageEvent,
    InboxMessageEventTarget,
    InboxMessageRow,
    InboxPageResult,
    OpenQuestionRow,
    OpenQuestionsResult,
    RegisterAgentQuery,
    RegisterAgentResult,
    SetLabelQuery,
    SetLabelResult,
    SetStepsQuery,
    StepsResult,
)

_CALLER = "0190a000-0000-7000-8000-000000000001"
_STRINGS = TypeAdapter(list[str])
_OBJ = TypeAdapter(dict[str, object])


def _set_steps_schema() -> dict[str, object]:
    return SetStepsQuery.model_json_schema()


def test_self_queries_strictly_bound_caller_fields_and_arguments() -> None:
    for model, args in (
        (RegisterAgentQuery, {"label": "   "}),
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
    schema = _set_steps_schema()
    assert schema["additionalProperties"] is False
    assert "allOf" in schema
    assert set(_STRINGS.validate_python(schema["required"])) == {"caller", "steps"}


def test_self_results_keep_their_wire_names_and_optional_fields() -> None:
    host_messages: list[InboxMessageRow] = [
        HostInboxMessage(
            id=1,
            from_principal="user",
            from_alias=None,
            content="hi",
            created_at=None,
            operation_key="op",
            delivery=InboxDelivery.STEER,
            quote=None,
        )
    ]
    page = InboxPageResult(
        agent_uuid=_CALLER,
        messages=host_messages,
    )
    assert page.model_dump(mode="json") == {
        "agent_uuid": _CALLER,
        "messages": [
            {
                "id": 1,
                "from_principal": "user",
                "from_alias": None,
                "content": "hi",
                "created_at": None,
                "operation_key": "op",
                "delivery": "steer",
                "quote": None,
            }
        ],
    }
    attached_messages: list[InboxMessageRow] = [
        ClientInboxMessage(
            id=2,
            operation_id="a" * 64,
            content="hi",
            delivery=InboxDelivery.QUEUE,
        )
    ]
    attached = InboxPageResult(
        agent_uuid=_CALLER,
        messages=attached_messages,
    )
    assert attached.model_dump(mode="json")["messages"] == [
        {"id": 2, "operation_id": "a" * 64, "content": "hi", "delivery": "queue"}
    ]
    assert InboxAckResult(agent_uuid=_CALLER, acked=1).model_dump(mode="json") == {
        "agent_uuid": _CALLER,
        "acked": 1,
    }
    assert (
        InboxAckResult(agent_uuid=_CALLER, acked=0, already_acked=True).model_dump(mode="json")[
            "already_acked"
        ]
        is True
    )
    assert (
        DisplayToUserResult.model_validate(
            {
                "agent_uuid": _CALLER,
                "display_id": 7,
                "publication_id": 7,
                "content": "done",
                "suggestions": [],
                "created_at": "2026-12-19T12:00:00+00:00",
            }
        ).model_dump(mode="json")["publication_id"]
        == 7
    )
    assert RegisterAgentResult(alias=1, uuid=_CALLER, label="L").label == "L"
    assert SetLabelResult(agent_alias=405, agent_uuid=_CALLER, label=None).label is None
    assert (
        CloseQuestionResult(agent_alias=None, agent_uuid=_CALLER, question_id=3, closed=True).closed
        is True
    )
    assert AskQuestionsResult(
        agent_alias=None,
        agent_uuid=_CALLER,
        question_ids=[1, 2],
        operation_key="k",
    ).question_ids == [1, 2]
    assert (
        OpenQuestionsResult(
            agent_uuid=_CALLER,
            questions=[
                OpenQuestionRow.model_validate(
                    {
                        "id": 1,
                        "created_at": "2026-12-19T12:00:00Z",
                        "title": "Q",
                        "content": None,
                        "question": {"type": "text"},
                    }
                )
            ],
        )
        .questions[0]
        .title
        == "Q"
    )
    assert (
        StepsResult.model_validate(
            {
                "agent_alias": None,
                "agent_uuid": _CALLER,
                "goal": "G",
                "steps": [
                    {
                        "title": "T",
                        "status": "in_progress",
                        "status_changed_at": "2026-12-19T12:00:00Z",
                    }
                ],
                "updated_at": "2026-12-19T12:00:00Z",
                "max_visible_items": 6,
            }
        ).goal
        == "G"
    )


def test_client_inbox_message_keeps_its_native_transcript_constraints() -> None:
    message = ClientInboxMessage(
        id=2,
        operation_id="a" * 64,
        content="hi",
        delivery=InboxDelivery.QUEUE,
    )
    assert message.id == 2
    for invalid in (
        {"id": 0, "operation_id": "a" * 64, "content": "hi", "delivery": "steer"},
        {"id": 2, "operation_id": "not-hex", "content": "hi", "delivery": "steer"},
        {"id": 2, "operation_id": "a" * 64, "content": "", "delivery": "steer"},
        {"id": 2, "operation_id": "a" * 64, "content": "hi", "delivery": "steer", "extra": 1},
    ):
        with pytest.raises(ValidationError):
            _ = ClientInboxMessage.model_validate(invalid)


_VALID_EVENT = {
    "inbox_id": 7,
    "agent_uuid": "0190a000-0000-7000-8000-000000000001",
    "agent_alias": 405,
    "from_principal": "user",
    "from_alias": None,
    "content": "hello",
    "created_at": "2026-12-15T12:00:00Z",
    "delivery": "steer",
}


def test_inbox_message_event_schema_requires_the_current_fields() -> None:
    schema = _OBJ.validate_python(InboxMessageEvent.model_json_schema(mode="serialization"))
    assert INBOX_MESSAGE_RECEIVED_EVENT_NAME == "inbox.message_received"
    assert schema["additionalProperties"] is False
    assert set(_STRINGS.validate_python(schema["required"])) == {
        "inbox_id",
        "agent_uuid",
        "from_principal",
        "content",
        "created_at",
        "delivery",
    }
    assert set(_OBJ.validate_python(schema["properties"])) == {
        "inbox_id",
        "agent_uuid",
        "agent_alias",
        "from_principal",
        "from_alias",
        "content",
        "created_at",
        "delivery",
    }
    target = _OBJ.validate_python(InboxMessageEventTarget.model_json_schema())
    assert target["additionalProperties"] is False
    assert target["required"] == ["agent_uuid"]


def test_inbox_message_event_rejects_missing_and_malformed_fields() -> None:
    event = InboxMessageEvent.model_validate(_VALID_EVENT)
    assert event.model_dump(mode="json") == _VALID_EVENT
    for field, value in (
        ("inbox_id", 0),
        ("inbox_id", True),
        ("agent_uuid", ""),
        ("from_principal", ""),
        ("created_at", ""),
        ("delivery", "later"),
        ("extra", True),
    ):
        with pytest.raises(ValidationError):
            _ = InboxMessageEvent.model_validate({**_VALID_EVENT, field: value})
    for missing in (
        "inbox_id",
        "agent_uuid",
        "from_principal",
        "content",
        "created_at",
        "delivery",
    ):
        args = {key: value for key, value in _VALID_EVENT.items() if key != missing}
        with pytest.raises(ValidationError):
            _ = InboxMessageEvent.model_validate(args)
    with pytest.raises(ValidationError):
        _ = InboxMessageEventTarget.model_validate({"agent_uuid": "x", "extra": True})
