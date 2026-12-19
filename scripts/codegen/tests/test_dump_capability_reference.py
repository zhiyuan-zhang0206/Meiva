from __future__ import annotations

from dataclasses import replace

import pytest

from scripts.codegen import dump_capability_reference as reference
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.operator.table import (
    OperationBinding,
)


def test_checked_in_reference_matches_the_operation_table() -> None:
    assert reference.REFERENCE_PATH.read_text(encoding="utf-8") == reference.render_reference(
        OPERATIONS
    )


def test_render_is_deterministic_and_has_no_timestamp() -> None:
    rows = tuple(OPERATIONS)
    first = reference.render_reference(rows)
    assert reference.render_reference(reversed(rows)) == first
    assert "2026-" not in first


def test_render_lists_every_operation_with_its_reference_facts() -> None:
    rendered = reference.render_reference(OPERATIONS)
    for operation in OPERATIONS:
        assert f"| `{operation.key}` |" in rendered
    assert "| `list_agents` | peer |" in rendered
    assert "`ReadAgentDirectory` -> `AgentDirectoryRead`" in rendered
    assert "`AgentDirectoryQuery` -> `AgentDirectoryPage[int]`" in rendered
    assert "`POST /host-local/roster`" in rendered
    assert "`OperatorEmpty` -> `JSONAnswer`" in rendered


def test_render_fails_loudly_on_an_empty_summary() -> None:
    row = next(operation for operation in OPERATIONS if operation.mcp is not None)
    broken = replace(row, key="missing_summary", description="   ")
    with pytest.raises(ValueError, match="missing_summary has an empty summary"):
        _ = reference.render_reference((broken,))


def test_render_fails_loudly_on_a_missing_contract() -> None:
    broken = OperationBinding(
        key="missing_contract", description="An operation without a surface.", family="test"
    )
    with pytest.raises(ValueError, match="missing_contract has no contract"):
        _ = reference.render_reference((broken,))


def test_render_fails_loudly_on_a_missing_response_contract() -> None:
    row = next(
        operation
        for operation in OPERATIONS
        if isinstance(operation.sdk, AgentSdkBinding)
        and operation.mcp is None
        and operation.operator is None
    )
    sdk = row.sdk
    assert isinstance(sdk, AgentSdkBinding)
    broken = replace(row, key="missing_response", sdk=replace(sdk, result=None))
    with pytest.raises(ValueError, match="missing_response has no SDK response contract"):
        _ = reference.render_reference((broken,))
