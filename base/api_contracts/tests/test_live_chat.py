from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    AdvanceChatSeen,
    ChatViewState,
    LiveOperations,
    LiveShell,
    LiveSubagent,
)

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_NOW = datetime(2026, 12, 16, tzinfo=UTC)


def test_live_subagent_validates_platform_and_harness_identities() -> None:
    platform = LiveSubagent(
        agent=_AGENT,
        alias="405",
        label="Worker",
        status="running",
        harness=Harness.CODEX,
        node="mini",
        model="gpt-5.4",
        last_active_at=_NOW,
        display_to_user=False,
    )
    assert platform.source == "platform"
    assert platform.external_id is None

    harness = LiveSubagent(
        source="harness",
        external_id="conv-abc",
        label="Codebase Researcher",
        status="running",
        harness=Harness.ANTIGRAVITY,
        node="mini",
        started_at=_NOW,
        last_active_at=_NOW,
        active_workers_count=2,
    )
    assert harness.agent is None
    assert harness.display_to_user is False

    for bad in (
        {
            "source": "platform",
            "external_id": "conv-abc",
            "status": "running",
            "harness": "codex",
            "node": "mini",
        },
        {
            "source": "harness",
            "agent": str(_AGENT),
            "external_id": "conv-abc",
            "status": "running",
            "harness": "codex",
            "node": "mini",
        },
        {
            "source": "harness",
            "external_id": "conv-abc",
            "status": "running",
            "harness": "codex",
            "node": "mini",
            "display_to_user": True,
        },
    ):
        with pytest.raises(ValidationError):
            _ = LiveSubagent.model_validate(bad)


def test_live_shell_validates_platform_and_harness_identities() -> None:
    platform = LiveShell(
        task_id="shell:0",
        source="platform",
        label="dev-box",
        started_at=_NOW,
        shell_session_id=0,
    )
    assert platform.harness is None

    harness = LiveShell(
        task_id="harness:cmd-1",
        source="harness",
        harness=Harness.CLAUDE_CODE,
        label="pnpm test --watch",
        started_at=_NOW,
    )
    assert harness.shell_session_id is None

    for bad in (
        {"task_id": "shell:0", "source": "platform", "shell_session_id": None},
        {"task_id": "harness:0", "source": "platform", "shell_session_id": 0},
        {"task_id": "harness:cmd-1", "source": "harness", "inspectable": True},
        {"task_id": "harness:cmd-1", "source": "harness", "shell_session_id": 1},
    ):
        with pytest.raises(ValidationError):
            _ = LiveShell.model_validate(bad)


def test_live_operations_omits_unset_activity_and_serializes_granted_activity() -> None:
    external_caps = LiveOperations(submit=True, stop=False)
    assert external_caps.activity is None
    assert "activity" not in external_caps.model_dump(mode="json")

    cluster_caps = LiveOperations(submit=True, stop=False, activity=True)
    assert cluster_caps.activity is True
    assert cluster_caps.model_dump(mode="json")["activity"] is True


def test_chat_view_and_advance_seen_use_the_stored_sequence():
    view = ChatViewState(
        hidden=False,
        unread=False,
        seen_seq="0",
        manual_unread_revision=None,
        has_open_question=False,
    )
    assert view.seen_seq == "0"
    command = AdvanceChatSeen(action="advance_chat_seen", up_to_seq="7")
    assert command.up_to_seq == "7"
    with pytest.raises(ValidationError):
        _ = ChatViewState(
            hidden=False,
            unread=False,
            seen_seq="01",
            manual_unread_revision=None,
            has_open_question=False,
        )
    with pytest.raises(ValidationError):
        _ = AdvanceChatSeen(action="advance_chat_seen", up_to_seq="0")
