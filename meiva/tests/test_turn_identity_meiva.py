from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from uuid import UUID

import pytest

from meiva.sdk_surface import agent_identity
from meiva.support.context import MeivaContext
from meiva.support.context.identity import AgentIdentity
from meiva.support.context.tests.agents import agent_uuid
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


def test_sdk_threads_use_one_local_binding_without_patching_thread_start() -> None:
    import threading

    def read_identity(_: int) -> UUID:
        return agent_identity.require_agent_id()

    start = threading.Thread.start
    pin_agent(88)
    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(read_identity, range(4))) == [agent_uuid(88)] * 4
    pin_no_identity()
    assert threading.Thread.start is start
    assert threading.Thread.start.__module__ == "threading"
