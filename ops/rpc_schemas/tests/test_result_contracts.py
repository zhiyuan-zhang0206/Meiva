import pytest
from pydantic import ValidationError

from ops.rpc_schemas import LaunchAgentRequest


@pytest.mark.parametrize(
    "payload",
    [
        {"agent_id": 7},
        {"agent_id": 7, "launch_attempt_id": None},
        {"agent_id": 7, "launch_attempt_id": "invalid"},
        *[
            {
                "agent_id": 7,
                "launch_attempt_id": "00000000-0000-0000-0000-000000000001",
                field: None,
            }
            for field in ("prompt", "prompt_source", "label")
        ],
    ],
)
def test_launch_rejects_missing_attempt_and_retired_prompt_fields(
    payload: dict[str, object],
) -> None:
    with pytest.raises(ValidationError):
        LaunchAgentRequest.model_validate(payload)
