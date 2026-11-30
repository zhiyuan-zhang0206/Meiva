"""Home-machine launch and lifecycle operations."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from psycopg_pool import ConnectionPool

from base.api_contracts.agent_contract import InterruptResult, RestartResult
from base.config import settings
from base.db import Database
from base.events.live.bus import EventBus
from base.lm.catalog import ModelCatalog
from ops.lifecycle.deferred_restart import defer_restart_blocking
from ops.lifecycle.events import (
    publish_inbound_arrived as publish_inbound_arrived,
)
from ops.lifecycle.events import (
    publish_question_asked as publish_question_asked,
)
from ops.lifecycle.events import (
    publish_question_resolved as publish_question_resolved,
)
from ops.lifecycle.hosted_turn import LocalAgentHost, cancel_hosted_turn, release_agent_on_host
from ops.lifecycle.launch import launch_agent_op as launch_agent_op
from ops.rpc_schemas import (
    InterruptAgentResponse,
    ReleaseAgentRequest,
    ReleaseAgentResponse,
    RestartAgentRequest,
    RestartAgentResponse,
)


async def interrupt_hosted_turn_op(
    agent_id: int, *, host: LocalAgentHost
) -> InterruptAgentResponse:
    cancelled = await cancel_hosted_turn(agent_id, host=host, rearm=True)
    return InterruptAgentResponse(
        status=InterruptResult.INTERRUPTED if cancelled else InterruptResult.NOT_RUNNING
    )


async def restart_agent_op(
    db: Database,
    bus: EventBus,
    agent_id: int,
    body: RestartAgentRequest,
    db_pool: ConnectionPool,
    *,
    catalog: ModelCatalog,
    default_model: str,
    home: Path,
    require_quiescent: bool = False,
) -> RestartAgentResponse:
    if require_quiescent and body.at_turn_end:
        raise ValueError("scheduled attempts cannot use at_turn_end")
    iid = await asyncio.to_thread(
        defer_restart_blocking,
        db,
        bus,
        agent_id,
        body,
        db_pool,
        catalog=catalog,
        default_model=default_model,
        home=home,
        require_quiescent=require_quiescent,
    )
    await publish_inbound_arrived(
        bus,
        agent_id,
        iid,
        "restart",
        "self" if body.at_turn_end else body.source,
        body.message,
    )
    return RestartAgentResponse(status=RestartResult.ENQUEUED)


_LIFECYCLE_PATH = re.compile(
    r"^/api/agents/(?P<id>\d+)/(?P<action>release|restart|restart-scheduled|interrupt)$"
)


def local_agent_host(home: Path, *, health_port: int) -> LocalAgentHost:
    return LocalAgentHost(home=home, health_port=health_port)


async def lifecycle_op(
    db: Database,
    bus: EventBus,
    path: str,
    body: dict[str, object],
    db_pool: ConnectionPool,
    *,
    catalog: ModelCatalog,
    home: Path,
    agent_host_port: int,
) -> ReleaseAgentResponse | RestartAgentResponse | InterruptAgentResponse:
    match = _LIFECYCLE_PATH.fullmatch(path)
    if match is None:
        raise ValueError(f"lifecycle path not recognized: {path!r}")
    agent_id = int(match.group("id"))
    action = match.group("action")
    host = local_agent_host(home, health_port=agent_host_port)
    if action == "interrupt":
        return await interrupt_hosted_turn_op(agent_id, host=host)
    if action == "release":
        return await release_agent_on_host(
            agent_id, ReleaseAgentRequest.model_validate(body), host=host
        )
    return await restart_agent_op(
        db,
        bus,
        agent_id,
        RestartAgentRequest.model_validate(body),
        db_pool,
        catalog=catalog,
        default_model=settings.lm.llm_model,
        home=home,
        require_quiescent=action == "restart-scheduled",
    )
