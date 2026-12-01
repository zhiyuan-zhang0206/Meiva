import pytest
from pydantic import ValidationError

from base.api_contracts.agent_contract import AgentStatus, RestartResult
from ops.rpc_schemas import RestartAgentResponse


def test_restart_result_reuses_the_operation_enum() -> None:
    response = RestartAgentResponse.model_validate({"status": "enqueued"})
    assert response.status is RestartResult.ENQUEUED
    assert response.model_dump(mode="json")["status"] == "enqueued"
    with pytest.raises(ValidationError):
        RestartAgentResponse.model_validate({"status": "unrecognized"})


def test_agent_status_accepts_only_running_and_idling() -> None:
    assert {status.value for status in AgentStatus} == {"running", "idling"}
    with pytest.raises(ValueError):
        AgentStatus("terminated")
    with pytest.raises(ValueError):
        AgentStatus("unrecognized")
