from __future__ import annotations

import pytest

from base.api_contracts.runtime.agent.identity import AgentIdentity
from base.tests.agent_ids import agent_uuid
from meiva.sdk_surface.context.process import agent_identity
from meiva.sdk_surface.context.process.model.context import MeivaContext
from meiva.tests.fixtures.pin_agent import pin_agent, pin_no_identity


@pytest.fixture(autouse=True)
def _reset_process_slots() -> None:
    pin_no_identity()


def test_turn_metadata_cannot_override_a_local_sdk_binding() -> None:
    pin_agent(
        11,
        owns_loop=True,
    )
    turn = MeivaContext(identity=AgentIdentity(agent_uuid(22), True))
    assert agent_identity.require_agent_id(turn) == agent_uuid(22)
    assert agent_identity.agent_id() == agent_uuid(11)
    assert agent_identity.require_agent_id() == agent_uuid(11)


def test_host_identity_requires_the_callers_explicit_context() -> None:
    context = MeivaContext(identity=AgentIdentity(agent_uuid(33), True))
    pin_agent(None)
    assert agent_identity.agent_id() is None
    with pytest.raises(RuntimeError, match="no established agent identity"):
        agent_identity.require_agent_id()
    with pytest.raises(RuntimeError, match="established agent identity"):
        agent_identity.assert_self_action("terminate")
    assert agent_identity.require_agent_id(context) == agent_uuid(33)
