import json
from typing import Any

import pytest

from base.events.live.projection import (
    GLOBAL_ROLES,
    SYSTEM_ROLES,
    AgentSpawned,
    AgentUpdated,
    Cancelled,
    ChatDelta,
    ChatStart,
    CodeDelta,
    CodeStart,
    CompactDone,
    CompactFinished,
    CompactRequest,
    CompactStarted,
    Error,
    ExecOutput,
    ExecOutputChunk,
    ExecStart,
    InboundArrived,
    InboundCommitted,
    LabelUpdated,
    LLMDone,
    LLMKeepalive,
    OngoingChanged,
    QuestionAsked,
    QuestionResolved,
    ReasoningDelta,
    ReasoningStart,
    TokenUsage,
    ToUserChanged,
)

FROZEN_WIRE: list[tuple[type, str, dict[str, Any]]] = [
    (ToUserChanged, "to_user_changed", {}),
    (OngoingChanged, "ongoing_changed", {}),
    (AgentSpawned, "agent_spawned", {}),
    (AgentUpdated, "agent_updated", {}),
    (
        ChatStart,
        "chat_start",
        {
            "item_id": "5.0",
            "non_human_wake": False,
            "explicit_visibility": False,
            "delivery_mode": None,
            "source_message_id": None,
        },
    ),
    (
        ChatDelta,
        "chat_delta",
        {
            "item_id": "5.0",
            "content": "hello",
            "non_human_wake": False,
            "explicit_visibility": False,
            "delivery_mode": None,
            "source_message_id": None,
        },
    ),
    (CompactRequest, "compact_request", {"content": "[compact requested, 5 chars]"}),
    (CompactDone, "compact_done", {}),
    (
        CompactStarted,
        "compact_started",
        {
            "compact_id": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
            "started_at": "2026-09-14T02:15:00+00:00",
            "mode": "request",
        },
    ),
    (
        CompactFinished,
        "compact_finished",
        {
            "compact_id": "1a2b3c4d5e6f7a8b9c0d1e2f3a4b5c6d",
            "status": "success",
            "finished_at": "2026-09-14T02:15:24+00:00",
        },
    ),
    (CodeStart, "code_start", {"item_id": "5.1"}),
    (CodeDelta, "code_delta", {"item_id": "5.1", "content": "meiva."}),
    (ReasoningStart, "reasoning_start", {"item_id": "5.0"}),
    (ReasoningDelta, "reasoning_delta", {"item_id": "5.0", "content": "thinking"}),
    (ExecStart, "exec_start", {"item_id": "5.0"}),
    (ExecOutput, "exec_output", {"item_id": "6.0", "content": "stdout:\nok"}),
    (
        Error,
        "error",
        {
            "content": "agent processing error: Foo",
            "error_class": "permanent",
            "provider": "deepseek",
            "status": 400,
            "reason": "bad_request",
            "blocked": True,
            "recovery": "Choose a different model overlay, then send a new message.",
        },
    ),
    (Cancelled, "cancelled", {}),
    (
        InboundArrived,
        "inbound_arrived",
        {"inbound_id": 42, "kind": "chat", "source": "user", "content": "hi"},
    ),
    (InboundCommitted, "inbound_committed", {"inbound_id": 42}),
    (TokenUsage, "token_usage", {"input_tokens": 1234, "output_tokens": 56, "reasoning_tokens": 0}),
    (LLMKeepalive, "llm_keepalive", {"msg_idx": 5, "content": ""}),
    (LLMDone, "llm_done", {}),
    (
        ExecOutputChunk,
        "exec_output_chunk",
        {"item_id": "6.0", "content": "partial stdout", "keepalive": False},
    ),
    (LabelUpdated, "label_updated", {"label": "my label"}),
    (
        QuestionAsked,
        "question_asked",
        {"question_id": 7, "title": "migration done"},
    ),
    (
        QuestionResolved,
        "question_resolved",
        {"question_id": 7},
    ),
]


def test_system_roles_includes_chat_streaming():
    assert "chat_start" in SYSTEM_ROLES
    assert "chat_delta" in SYSTEM_ROLES


def test_system_roles_includes_inbound_arrived_and_compact():
    assert "inbound_arrived" in SYSTEM_ROLES
    assert "compact_done" in SYSTEM_ROLES
    assert "code_delta" in SYSTEM_ROLES


def test_system_roles_includes_protocol_acks():
    assert "inbound_committed" in SYSTEM_ROLES
    assert "llm_done" in SYSTEM_ROLES
    assert "token_usage" in SYSTEM_ROLES


def test_global_roles_is_low_frequency_subset_of_system_roles():
    assert GLOBAL_ROLES < SYSTEM_ROLES

    high_frequency = {
        "chat_start",
        "chat_delta",
        "code_start",
        "code_delta",
        "reasoning_start",
        "reasoning_delta",
        "exec_start",
        "exec_output_chunk",
        "exec_output",
        "timeline_snapshot",
        "token_usage",
    }
    assert GLOBAL_ROLES.isdisjoint(high_frequency)

    assert {
        "agent_spawned",
        "agent_updated",
        "label_updated",
        "to_user_changed",
        "ongoing_changed",
        "workspace_panels_resync",
        "question_asked",
        "question_resolved",
        "notification",
    } == GLOBAL_ROLES


def test_exec_wire_preserves_explicit_call_item_identity() -> None:
    start = ExecStart(agent_id=7, item_id="5.0", call_item_id="4.1")
    done = ExecOutput(agent_id=7, item_id="5.0", content="stdout", call_item_id="4.1")
    for event in (start, done):
        assert json.loads(event.model_dump_json())["call_item_id"] == "4.1"


@pytest.mark.parametrize(("cls", "expected_role", "extra"), FROZEN_WIRE)
def test_role_and_wire_shape_frozen(cls: type, expected_role: str, extra: dict[str, Any]) -> None:
    instance = cls(agent_id=7, **extra)
    assert instance.role == expected_role

    data = json.loads(instance.model_dump_json())
    assert data["agent_id"] == 7
    assert data["role"] == expected_role
    for k, v in extra.items():
        assert data[k] == v

    assert set(data.keys()) == {"agent_id", "role", *extra.keys()}


def test_role_registry_matches_event_union() -> None:
    from typing import get_args

    from base.events.live.projection import ROLE_CLASSES, Event

    union = get_args(Event)[0]
    union_classes = set(get_args(union))
    registry_classes = {cls for cls, _ in ROLE_CLASSES}
    assert union_classes == registry_classes, (
        f"Event union ({len(union_classes)} classes) and ROLE_CLASSES "
        f"({len(registry_classes)} entries) drifted apart"
    )


def test_derived_role_sets_match_registry_flags() -> None:
    from base.events.live.projection import GLOBAL_ROLES, ROLE_CLASSES, SYSTEM_ROLES

    assert frozenset(cls.model_fields["role"].default for cls, _ in ROLE_CLASSES) == SYSTEM_ROLES
    assert (
        frozenset(cls.model_fields["role"].default for cls, g in ROLE_CLASSES if g) == GLOBAL_ROLES
    )
    assert GLOBAL_ROLES <= SYSTEM_ROLES


def test_timeline_snapshot_retires_is_on_the_wire_only_when_non_empty() -> None:
    from base.events.live.projection import EVENT_ADAPTER, TimelineSnapshot

    plain = json.loads(TimelineSnapshot(agent_id=7, items=[], msg_count=1).model_dump_json())
    assert "retires" not in plain

    retiring = TimelineSnapshot(agent_id=7, items=[], msg_count=1, retires=["live.t1.0"])
    wire = retiring.model_dump_json()
    assert json.loads(wire)["retires"] == ["live.t1.0"]
    parsed = EVENT_ADAPTER.validate_json(wire)
    assert isinstance(parsed, TimelineSnapshot)
    assert parsed.retires == ["live.t1.0"]
    bare = EVENT_ADAPTER.validate_json(json.dumps(plain))
    assert isinstance(bare, TimelineSnapshot)
    assert bare.retires == []
