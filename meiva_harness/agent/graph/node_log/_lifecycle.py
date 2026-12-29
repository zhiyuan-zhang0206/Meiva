from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator, Sequence
from uuid import UUID

from langchain_core.messages import BaseMessage

from base.log import logger
from meiva_harness.context.turn.progress import TurnProgress
from meiva_harness.context.turn.resources import MeivaHarnessTurn

_NODE_EXIT_AGGREGATE: dict[UUID, list[dict[str, str | float]]] = {}

_NODE_EXIT_AGGREGATE_CAP = 32


# meiva:link meiva_harness/agent/graph/docs/node-lifecycle.md
def flush_node_exit_aggregate(agent_id: UUID) -> None:
    entries = _NODE_EXIT_AGGREGATE.pop(agent_id, [])
    if not entries:
        return
    logger.info(
        "[node exits] {count}",
        event="node_exit",
        agent_id=agent_id,
        count=len(entries),
        nodes=entries,
    )


# meiva:link meiva_harness/agent/graph/docs/node-lifecycle.md
def _accumulate_node_exit(
    agent_id: UUID,
    node_name: str,
    outcome: str,
    duration_seconds: float,
) -> None:
    entries = _NODE_EXIT_AGGREGATE.setdefault(agent_id, [])
    entries.append(
        {
            "node": node_name,
            "outcome": outcome,
            "duration_seconds": duration_seconds,
        }
    )
    if len(entries) >= _NODE_EXIT_AGGREGATE_CAP:
        flush_node_exit_aggregate(agent_id)


# meiva:note
# Wraps one graph node with its enter and exit records.
# Normal and cancelled exits buffer per agent until the turn boundary flush; an exception exit
# logs at once, inside the `except`, so the record carries the live traceback.
# meiva:link meiva_harness/agent/graph/docs/node-lifecycle.md
@contextlib.asynccontextmanager
async def node_lifecycle(
    node_name: str,
    *,
    messages: Sequence[BaseMessage],
    agent_id: UUID,
    turn_progress: TurnProgress,
    meiva_harness_turn: MeivaHarnessTurn | None = None,
    context_version: int = 0,
) -> AsyncGenerator[None]:
    if meiva_harness_turn is not None:
        meiva_harness_turn.context_version = context_version
    turn_progress.mark(agent_id)
    t0 = time.monotonic()
    logger.info(
        "[node enter {node}] msgs={msg_count}",
        event="node_enter",
        node=node_name,
        msg_count=len(messages),
    )
    try:
        yield
    except asyncio.CancelledError:
        _accumulate_node_exit(agent_id, node_name, "cancelled", time.monotonic() - t0)
        raise
    except BaseException as e:
        logger.opt(exception=True).info(
            "[node exit {node}] outcome=exception:{exc_name} {duration_seconds:.2f}s",
            event="node_exit",
            agent_id=agent_id,
            node=node_name,
            outcome=f"exception:{type(e).__name__}",
            exc_name=type(e).__name__,
            duration_seconds=time.monotonic() - t0,
        )
        raise
    else:
        _accumulate_node_exit(agent_id, node_name, "ok", time.monotonic() - t0)
