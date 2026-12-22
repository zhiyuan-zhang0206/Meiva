import asyncio
from collections.abc import Mapping

import pytest
from langchain_core.messages import BaseMessage, SystemMessage

from base.host.boundary.fields import (
    optional_float_field,
    optional_list_field,
)
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping, object_of
from base.log.tests.log_records import LogRecords
from meiva.support.context.tests.agents import agent_uuid
from meiva.support.turn_progress import TurnProgress
from meiva_harness.agent.graph import node_log
from meiva_harness.agent.graph.node_log import node_lifecycle

# The exit aggregate is process-wide, so this file needs an agent no other test binds.
_OWNER = 990_001


def _enter(messages: list[BaseMessage], *, node: str = "llm", agent_id: int = _OWNER):
    return node_lifecycle(
        node,
        messages=messages,
        agent_id=agent_uuid(agent_id),
        turn_progress=TurnProgress(),
    )


def _filler(count: int) -> list[BaseMessage]:
    return [SystemMessage(content="x")] * count


def _records(records: LogRecords, event: str) -> list[dict[str, object]]:
    return records.extras(event=event)


def _exit_nodes(exit_record: Mapping[str, object]) -> list[dict[str, object]]:
    nodes = optional_list_field(exit_record, "nodes")
    assert nodes is not None
    entries = [node for node in nodes if is_object_dict(node)]
    assert len(entries) == len(nodes)
    return entries


def _exit_exception(records: LogRecords) -> object:
    (record,) = records.events("node_exit")
    return object_mapping(record)["exception"]


async def test_a_normal_exit_stays_buffered_until_the_turn_boundary_flush(
    loguru_records: LogRecords,
) -> None:
    async with _enter(_filler(5)):
        pass

    enters = _records(loguru_records, "node_enter")
    assert [(r["node"], r["msg_count"]) for r in enters] == [("llm", 5)]
    assert _records(loguru_records, "node_exit") == []

    node_log.flush_node_exit_aggregate(agent_uuid(_OWNER))

    (exit_record,) = _records(loguru_records, "node_exit")
    assert exit_record["count"] == 1
    (node,) = _exit_nodes(exit_record)
    assert (node["node"], node["outcome"]) == ("llm", "ok")
    duration = optional_float_field(node, "duration_seconds")
    assert duration is not None and duration >= 0
    assert _exit_exception(loguru_records) is None


async def test_a_cancelled_exit_is_buffered_as_normal_flow_not_an_exception_record(
    loguru_records: LogRecords,
) -> None:
    with pytest.raises(asyncio.CancelledError):
        async with _enter(_filler(5)):
            raise asyncio.CancelledError

    assert _records(loguru_records, "node_exit") == []
    node_log.flush_node_exit_aggregate(agent_uuid(_OWNER))

    (exit_record,) = _records(loguru_records, "node_exit")
    assert [(n["node"], n["outcome"]) for n in _exit_nodes(exit_record)] == [("llm", "cancelled")]
    assert loguru_records.extras(event="node_exit", level="INFO") == [exit_record]


async def test_the_safety_cap_flushes_when_a_turn_never_reaches_claim(
    loguru_records: LogRecords,
) -> None:
    for _ in range(32):
        async with _enter(_filler(1)):
            pass

    (exit_record,) = _records(loguru_records, "node_exit")
    assert exit_record["count"] == 32
    assert len(_exit_nodes(exit_record)) == 32


async def test_an_exception_exit_logs_at_once_with_the_live_traceback(
    loguru_records: LogRecords,
) -> None:
    with pytest.raises(RuntimeError, match="simulated exec crash"):
        async with _enter(_filler(10), node="exec"):
            raise RuntimeError("simulated exec crash")

    (exit_record,) = _records(loguru_records, "node_exit")
    assert exit_record["outcome"] == "exception:RuntimeError"
    assert exit_record["agent_id"] == agent_uuid(_OWNER)
    assert loguru_records.extras(event="node_exit", level="INFO") == [exit_record]
    exception = _exit_exception(loguru_records)
    assert object_of(getattr, exception, "type") is RuntimeError
    value = object_of(getattr, exception, "value")
    assert isinstance(value, RuntimeError)
    assert "simulated exec crash" in str(value)


async def test_every_exit_record_names_its_owning_agent(loguru_records: LogRecords) -> None:
    async with _enter(_filler(1)):
        pass
    with pytest.raises(RuntimeError, match="simulated exec crash"):
        async with _enter(_filler(1), node="exec"):
            raise RuntimeError("simulated exec crash")
    node_log.flush_node_exit_aggregate(agent_uuid(_OWNER))

    exits = _records(loguru_records, "node_exit")
    assert [record["agent_id"] for record in exits] == [agent_uuid(_OWNER)] * 2
