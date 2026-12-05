from __future__ import annotations

import asyncio
import logging

import anyio.from_thread
from fastapi import HTTPException, Request
from pydantic import BaseModel

from base.agents.history.runtime_locators import (
    RECORD_BODY_CAPABILITY,
    RecordBodyBatch,
)
from base.agents.history.timeline_item import TimelineItem
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.agent_contract import reads_timeline_from_record
from base.api_contracts.reading import ReadingDirection
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import query_one
from base.host.boundary.json_values import is_object_list
from gateway.agents.history.configuration import request_timeline_read
from gateway.http.config import gateway_config, gateway_rpc, gateway_state
from gateway.message_admission.cursor import TimelineCursor
from gateway.message_admission.harness import agent_harness
from gateway.record_activity import settle_record_activity
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable
from ops.rpc_schemas import (
    HarnessTimelineReadRequest,
    HarnessTimelineWindow,
    RecordBodyBatchResult,
)

_log = logging.getLogger(__name__)

# meiva:note
# The gateway's side of a timeline that is read from the agent's CLI record: one `harness_timeline_read` operation to
# the machine the agent lives on, with the `gateway.timeline_read_timeout_seconds` deadline and no retry (a timeline read is
# asked again by the page).
# A machine that cannot be reached is a 503, as for any read of the agent's machine: the record is on that machine and
# nowhere else, so its history is not shown while it is offline; a machine whose last liveness probe (`machine_probe`, every ~30 s)
# found it offline is answered with that 503 at once, without dialing it (a dial to an unroutable address holds the request and its
# worker thread for the 10 s connect cap). A failure of the operation itself is a 502. The
# sync routes ask through the event loop that serves them (`anyio.from_thread.run`), and the reply-suggestion route
# (async) asks directly. Raising the default deadline from 3s to 15s keeps slow 3s-11.9s reads from 503ing, at the
# tradeoff that a stalled read holds an anyio worker thread (default limiter: 40 threads) up to 15s on sync routes.
# meiva:link docs/decisions/agents/graph/2026-11-13-timeline-read-from-the-record.md


class _MachineRow(BaseModel):
    machine: str
    online: bool | None


def _placement(request: Request, agent_id: int) -> tuple[str, bool | None, UserDeliveryMode]:
    with gateway_state(request).db_pool.connection() as conn:
        row = query_one(
            conn,
            _MachineRow,
            "SELECT a.machine, mp.online FROM agents_meta a "
            "LEFT JOIN machine_probe mp ON mp.machine_name = a.machine WHERE a.id = %s",
            (agent_id,),
        )
        if row is None:
            raise HTTPException(404, "Agent not found")
        mode = delivery_mode(conn, agent_id, gateway_config(request).user_delivery_mode)
    return row.machine, row.online, mode


async def fetch_record_window(
    request: Request,
    agent_id: int,
    harness: str,
    *,
    limit: int,
    before: int | None,
    reading_locator: str | None = None,
    reading_direction: ReadingDirection | None = None,
    floor: int | None = None,
    session_id: str | None = None,
) -> HarnessTimelineWindow:
    state = gateway_state(request)
    machine, online, mode = await asyncio.to_thread(_placement, request, agent_id)
    if online is False:
        raise HTTPException(503, "The agent's machine is unavailable")
    payload = HarnessTimelineReadRequest(
        agent_id=agent_id,
        harness=harness,
        limit=limit,
        before=before,
        explicit_visibility=mode.value == "prefix",
        delivery_mode=mode.value,
        reading_locator=reading_locator,
        reading_direction=reading_direction,
        floor=floor,
        session_id=session_id,
    )
    try:
        result = await gateway_rpc(request).dispatch_to_machine(
            state.db,
            target_machine=machine,
            kind="harness_timeline_read",
            payload=payload.wire_payload(),
            timeout_s=gateway_config(request).timeline_read_timeout_seconds,
            retries=0,
        )
    except ClusterOpUnreachable as exc:
        raise HTTPException(503, "The agent's machine is unavailable") from exc
    except ClusterOpFailed as exc:
        _log.warning("harness_timeline_read failed for agent %s: %s", agent_id, exc.result)
        raise HTTPException(502, "The agent's machine could not read the timeline") from exc
    window = HarnessTimelineWindow.model_validate(result)
    return await settle_record_activity(request, agent_id, window)


type RecordBodyCapability = frozenset[int] | RuntimeBodyState


async def probe_record_body_capability(request: Request, machine: str) -> RecordBodyCapability:
    # meiva:link base/agents/history/docs/range-read-contracts.md
    state = gateway_state(request)
    timeout = gateway_config(request).timeline_read_timeout_seconds
    try:
        async with asyncio.timeout(timeout):
            capability = await gateway_rpc(request).dispatch_to_machine(
                state.db,
                target_machine=machine,
                kind="status_probe",
                payload={RECORD_BODY_CAPABILITY: True},
                timeout_s=timeout,
                retries=0,
            )
    except TimeoutError:
        return RuntimeBodyState.TIMEOUT
    except ClusterOpUnreachable:
        return RuntimeBodyState.OFFLINE
    except ClusterOpFailed:
        return RuntimeBodyState.REVISION_PENDING
    versions = capability.get(RECORD_BODY_CAPABILITY)
    if not is_object_list(versions):
        return frozenset()
    return frozenset(version for version in versions if type(version) is int)


async def fetch_record_body_batch(
    request: Request,
    batch: RecordBodyBatch,
    *,
    machine: str,
    mode: UserDeliveryMode,
    capability: RecordBodyCapability | None = None,
) -> RecordBodyBatchResult | None:
    if capability is None:
        capability = await probe_record_body_capability(request, machine)
    if isinstance(capability, RuntimeBodyState):
        return RecordBodyBatchResult.from_batch(batch, capability)
    if batch.wire_version not in capability:
        return None
    state = gateway_state(request)
    timeout = gateway_config(request).timeline_read_timeout_seconds
    try:
        async with asyncio.timeout(timeout):
            payload = HarnessTimelineReadRequest(
                agent_id=batch.agent_id,
                harness=batch.harness,
                limit=len(batch.locators),
                explicit_visibility=mode.value == "prefix",
                delivery_mode=mode.value,
                body_batch=batch,
            )
            raw = await gateway_rpc(request).dispatch_to_machine(
                state.db,
                target_machine=machine,
                kind="harness_timeline_read",
                payload=payload.wire_payload(),
                timeout_s=timeout,
                retries=0,
            )
    except TimeoutError:
        return RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.TIMEOUT)
    except ClusterOpUnreachable:
        return RecordBodyBatchResult.from_batch(batch, RuntimeBodyState.OFFLINE)
    result = RecordBodyBatchResult.model_validate(raw)
    if [(row.seq, row.source_key) for row in result.bodies] != [
        (row.seq, row.source_key) for row in batch.locators
    ]:
        raise ValueError("The record body result does not match the requested identities")
    return result


def fetch_record_window_sync(
    request: Request,
    agent_id: int,
    harness: str,
    *,
    limit: int,
    before: int | None,
    floor: int | None = None,
    session_id: str | None = None,
) -> HarnessTimelineWindow:
    async def ask() -> HarnessTimelineWindow:
        return await fetch_record_window(
            request,
            agent_id,
            harness,
            limit=limit,
            before=before,
            floor=floor,
            session_id=session_id,
        )

    return anyio.from_thread.run(ask)


# meiva:note
# The window of an agent whose timeline is read from its CLI's record: the items, the record's size (the exclusive bound
# of their offsets, the timeline's `msg_count`) and whether older items exist. A page `before` an item asks for the window
# ending at that item's row; a cursor of another kind has nothing to ask the record.
def record_window_for(
    request: Request,
    agent_id: int,
    harness: str,
    limit: int,
    before: str | None,
    cursor: TimelineCursor | None,
) -> tuple[list[TimelineItem], int, bool]:
    if before is not None and (cursor is None or not cursor.is_harness or cursor.checkpoint_id):
        return [], 0, False
    offset = None if before is None or cursor is None else cursor.msg_idx
    window = fetch_record_window_sync(request, agent_id, harness, limit=limit, before=offset)
    return window.items, window.size, window.has_more


def _harness_of(request: Request, agent_id: int) -> str:
    with gateway_state(request).db_pool.connection() as conn:
        return agent_harness(conn, agent_id)


# meiva:note
# The newest window of an agent whose timeline is read from its record, or nothing for any other agent.
async def record_items_of(request: Request, agent_id: int) -> list[TimelineItem]:
    harness = await asyncio.to_thread(_harness_of, request, agent_id)
    if not reads_timeline_from_record(harness):
        return []
    limit = request_timeline_read(request).default_limit
    return (await fetch_record_window(request, agent_id, harness, limit=limit, before=None)).items
