import pytest
from pydantic import ValidationError

from base.cluster.authority.peer_contract.tests.signing import AGENT
from base.cluster.authority.peer_contract.trust import canonical_json
from services.agent_runner.agent_host.invocation.owner_runtime.peer.operator_wire import (
    LiveOperatorAgent,
)


def test_owner_model_is_optional_and_preserves_explicit_default_effort() -> None:
    row: dict[str, object] = {
        "agent": str(AGENT),
        "generation": 0,
        "harness": "codex",
        "node": "mini",
        "capabilities": {"submit": True, "stop": True},
    }
    current = LiveOperatorAgent.model_validate_json(canonical_json(row))
    assert "owner_model" not in current.model_dump(mode="json")

    facts = {"model": "gpt-5.6", "reasoning_effort": None}
    current = LiveOperatorAgent.model_validate_json(canonical_json({**row, "owner_model": facts}))
    assert current.model_dump(mode="json")["owner_model"] == facts
    for invalid in (
        {"model": "gpt-5.6"},
        {"model": " ", "reasoning_effort": None},
        {**facts, "credential": "not-display-metadata"},
    ):
        with pytest.raises(ValidationError):
            _ = LiveOperatorAgent.model_validate_json(
                canonical_json({**row, "owner_model": invalid})
            )
