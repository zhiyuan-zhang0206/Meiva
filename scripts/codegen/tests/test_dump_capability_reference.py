from __future__ import annotations

from dataclasses import replace

import pytest

from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.table import (
    OperationBinding,
)
from scripts.codegen import dump_capability_reference as reference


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
        and operation.user is None
    )
    sdk = row.sdk
    assert isinstance(sdk, AgentSdkBinding)
    broken = replace(row, key="missing_response", sdk=replace(sdk, result=None))
    with pytest.raises(ValueError, match="missing_response has no SDK response contract"):
        _ = reference.render_reference((broken,))
