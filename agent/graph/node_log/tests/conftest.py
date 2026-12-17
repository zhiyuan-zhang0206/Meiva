import pytest

from agent.graph import node_log
from base.log.tests.log_records import loguru_records as loguru_records


@pytest.fixture(autouse=True)
def fresh_process_state() -> None:
    node_log.flush_node_exit_aggregate(1)
