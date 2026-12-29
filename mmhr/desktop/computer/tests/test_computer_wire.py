from __future__ import annotations

import json
from pathlib import Path

from base.api_contracts.host.transport.status import (
    ComputerDaemonStatus,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva.support.context.tests.agents import agent_uuid

_CASES = object_of(
    json.loads,
    (
        Path(__file__).resolve().parents[4]
        / "base"
        / "api_contracts"
        / "tests"
        / "fixtures"
        / "computer_wire_cases.json"
    ).read_text(encoding="utf-8"),
)


def test_daemon_status_fixture_is_valid() -> None:
    assert is_object_dict(_CASES)
    raw_statuses = _CASES["daemon_status"]
    assert is_object_list(raw_statuses)
    statuses = [ComputerDaemonStatus.model_validate(case) for case in raw_statuses]
    assert [status.local_available for status in statuses] == [True, False]
    assert statuses[0].holder == agent_uuid(101)
