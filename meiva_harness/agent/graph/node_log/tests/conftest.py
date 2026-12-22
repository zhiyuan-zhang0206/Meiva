import pytest

from base.log.tests.log_records import loguru_records as loguru_records
from meiva.support.context.tests.agents import agent_uuid
from meiva_harness.agent.graph import node_log


@pytest.fixture(autouse=True)
def fresh_process_state() -> None:
    node_log.flush_node_exit_aggregate(agent_uuid(1))
