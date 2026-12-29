from __future__ import annotations

from datetime import UTC, datetime
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.chat.live_chat import (
    LiveDescendant,
    LiveShell,
)
from base.api_contracts.runtime.agent.agent_contract import Harness

_AGENT = UUID("0190a000-0000-7000-8000-000000000001")
_NOW = datetime(2026, 12, 16, tzinfo=UTC)


def test_live_descendant_validates_platform_and_harness_identities() -> None:
    platform = LiveDescendant(
        agent=_AGENT,
        alias="305",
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

    harness = LiveDescendant(
        source="harness",
        external_id="conv-abc",
        label="Codebase Researcher",
        status="running",
        harness=Harness.ANTIGRAVITY,
        node="mini",
        started_at=_NOW,
        last_active_at=_NOW,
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
            _ = LiveDescendant.model_validate(bad)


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
