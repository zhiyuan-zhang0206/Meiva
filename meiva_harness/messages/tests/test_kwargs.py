from __future__ import annotations

from langchain_core.messages import HumanMessage

from base.api_contracts.harness.values import NoteTag
from meiva_harness.messages.kwargs import (
    COMPACT_SUMMARY_HEADER,
    MeivaMsgType,
    is_compact_summary_text,
    read_meiva_kwargs,
)


def test_msg_type_value_set() -> None:
    assert {t.value for t in MeivaMsgType} == {
        "attach",
        "inbound",
        "system_note",
        "exec_output",
        "compact_summary",
        "compact_request",
    }


def test_note_tag_value_set() -> None:
    assert {tag.value for tag in NoteTag} == {
        "sdk_hint",
        "agent_reply",
        "non_human_wake",
        "reply_visibility",
        "compact_reminder",
        "compact_failed",
        "history_dump",
        "thinking_dropped",
        "silent_idle_continue",
        "turn_lost",
        "memory",
        "memory_write_check",
        "to_user_soft_limit",
        "lifecycle_terminate",
        "lifecycle_restart",
        "lifecycle_release",
        "lifecycle_interrupt",
        "lifecycle_resurrect",
        "heartbeat",
        "security",
        "context",
        "agent_id",
        "agent_memory",
        "inherited_memory",
        "project_skills",
        "preloaded_skills",
        "new_skills",
        "skill_recall",
        "exec_timeout",
        "timezone",
        "sdk_expand",
        "workspace_hygiene",
        "personal_dream",
        "agent_terminated",
        "harness_switch",
    }


def test_read_meiva_kwargs_is_live_view() -> None:
    msg = HumanMessage(content="x", additional_kwargs={"meiva_msg_type": "inbound"})
    kw = read_meiva_kwargs(msg)
    assert kw is msg.additional_kwargs
    assert kw.get("meiva_msg_type") == MeivaMsgType.INBOUND


def test_read_time_prefers_picked_up_over_created_at() -> None:
    from langchain_core.messages import AIMessage, HumanMessage

    from meiva_harness.messages.kwargs import message_read_time

    inbound = HumanMessage(
        content="x",
        additional_kwargs={
            "meiva_created_at": "2026-01-01T00:00:00+00:00",
            "meiva_picked_up_at": "2026-01-01T00:00:09+00:00",
        },
    )
    ai = AIMessage(content="y", additional_kwargs={"meiva_created_at": "2026-01-01T00:00:05+00:00"})
    assert message_read_time(inbound) == "2026-01-01T00:00:09+00:00"
    assert message_read_time(ai) == "2026-01-01T00:00:05+00:00"
    assert message_read_time(HumanMessage(content="legacy")) is None


def test_compact_summary_classifier_accepts_only_the_wrapped_form() -> None:
    wrapped = f"<context-summary>\n{COMPACT_SUMMARY_HEADER}\n\nbody\n</context-summary>"
    legacy_note = f"<system_note>\n{COMPACT_SUMMARY_HEADER}\n\nbody\n</system_note>"
    old = f"[system] {COMPACT_SUMMARY_HEADER}\n\nbody"
    assert is_compact_summary_text(wrapped)
    assert not is_compact_summary_text(legacy_note)
    assert not is_compact_summary_text(old)
