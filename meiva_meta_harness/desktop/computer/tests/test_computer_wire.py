from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from base.api_contracts.host.status import (
    ComputerDaemonStatus,
    ComputerTargetRow,
    RemoteBridgeHealth,
)
from meiva.support.context.tests.agents import agent_uuid

_CASES = json.loads(
    (
        Path(__file__).resolve().parents[4]
        / "base"
        / "api_contracts"
        / "tests"
        / "fixtures"
        / "computer_wire_cases.json"
    ).read_text(encoding="utf-8")
)


def test_daemon_status_fixture_is_valid() -> None:
    statuses = [ComputerDaemonStatus.model_validate(case) for case in _CASES["daemon_status"]]
    assert [status.local_available for status in statuses] == [True, False]
    assert statuses[0].holder == agent_uuid(101)


def test_remote_health_fixture_is_valid() -> None:
    health = [RemoteBridgeHealth.model_validate(case) for case in _CASES["remote_health"]]
    assert [item.session_aborted for item in health] == [False, True]
    assert health[0].lease_holder == f"meiva-agent-{agent_uuid(7)}"


def test_computer_target_row_rejects_unknown_fields() -> None:
    row = {
        "target": "local",
        "os": "macos",
        "status": "online",
        "held_by": None,
        "notes": "",
        "browser_status": "online",
    }
    assert ComputerTargetRow.model_validate(row).model_dump(mode="json") == row
    with pytest.raises(ValidationError):
        _ = ComputerTargetRow.model_validate({**row, "extra": True})
