import pytest

from base.log.tests.log_records import loguru_records as loguru_records
from meiva_harness.agent.graph import node_log


@pytest.fixture(autouse=True)
def fresh_process_state() -> None:
    node_log.flush_node_exit_aggregate(1)
