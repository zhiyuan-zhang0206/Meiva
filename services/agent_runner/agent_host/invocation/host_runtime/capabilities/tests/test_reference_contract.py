"""Every capability operation row publishes a summary and a typed contract."""

from __future__ import annotations

from pydantic import BaseModel

from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
    AgentSdkBinding,
    OperationBinding,
)


def _assert_model(model: type[BaseModel] | None, operation_key: str) -> None:
    assert model is not None, operation_key
    assert model.__name__.strip(), operation_key


def _assert_sdk(operation: OperationBinding) -> None:
    sdk = operation.sdk
    assert sdk is not None, operation.key
    _assert_model(sdk.request, operation.key)
    _assert_model(sdk.result, operation.key)
    if isinstance(sdk, AgentSdkBinding):
        assert sdk.grant_label.strip(), operation.key


def test_every_operation_row_has_a_summary_and_a_contract() -> None:
    for operation in OPERATIONS:
        assert operation.description.strip(), operation.key
        assert operation.family.strip(), operation.key
        surfaces: list[str] = []
        if operation.sdk is not None:
            _assert_sdk(operation)
            surfaces.append("sdk")
        if operation.mcp is not None:
            _assert_model(operation.mcp.query, operation.key)
            _assert_model(operation.mcp.result, operation.key)
            surfaces.append("mcp")
        if operation.operator is not None:
            _assert_model(operation.operator.request, operation.key)
            surfaces.append("operator")
        assert surfaces, operation.key
