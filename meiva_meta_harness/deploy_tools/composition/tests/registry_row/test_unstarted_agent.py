"""An Agent its Host has and did not start is found there, and a sender is told so."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import (
    CROSS_PARENT_ALIAS,
    PeerNodeFixture,
    two_node_birth_cluster,
)
from meiva_meta_harness.domain.inbox.host_write import MessageNotDeliveredError, OperationKey
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.host import HOST_DB

_REASON = f"agent {AGENT} is on Host mini, which has not started it"


async def _send(sender: PeerNodeFixture) -> str:
    """Why the message was not delivered."""
    with pytest.raises(MessageNotDeliveredError) as raised:
        _ = await sender.delivery.send_from_node(AGENT, OperationKey("schedule:1"), "hello")
    return str(raised.value)


async def test_a_sender_on_any_host_learns_that_the_target_was_not_started(tmp_path: Path) -> None:
    async with two_node_birth_cluster(tmp_path) as (mini, air):
        mini.active.discard(AGENT)

        assert await _send(air) == f"Not delivered: Host mini refused the message: {_REASON}."
        assert await _send(mini) == f"Not delivered: {_REASON}."


async def test_the_directory_names_the_host_of_an_unstarted_agent(tmp_path: Path) -> None:
    async with two_node_birth_cluster(tmp_path) as (mini, air):
        started = await air.directory.find(AGENT)
        assert started is not None and started.node == "mini"
        _ = mini.roster.pop(AGENT)
        mini.active.discard(AGENT)

        for target in (AGENT, CROSS_PARENT_ALIAS):
            found = await air.directory.find(target)
            assert found is not None
            assert (found.agent, found.node, found.harness) == (AGENT, "mini", started.harness)
        # A listing shows the Agents that run.
        listed = await air.directory.snapshot()
        assert listed.replies["mini"].agents == ()


async def test_a_deactivated_agent_is_found_on_no_host(tmp_path: Path) -> None:
    async with two_node_birth_cluster(tmp_path) as (mini, air):
        node = mini.writes.node
        with HOST_DB.write(node.host_db, darwin=False, timeout_s=2) as conn:
            _ = conn.execute(
                "UPDATE host_agent_registry SET entry_json = ? WHERE agent_uuid = ?",
                (json.dumps({"activate": False}), str(AGENT)),
            )

        assert await air.directory.find(AGENT) is None
        assert await _send(air) == f"Not delivered: no machine hosts agent {AGENT}."
