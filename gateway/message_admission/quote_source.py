# meiva:link gateway/message_admission/README.md

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from fastapi import HTTPException, Request
from langchain_core.messages import BaseMessage
from pydantic import BaseModel, ValidationError

from base.agents.epochs.chain import usable_epochs
from base.agents.epochs.model import HarnessEpoch
from base.agents.epochs.native_slice import (
    NativeEpochSlice,
    effective_native_stamps,
    moment_of,
    native_slice_of,
)
from base.agents.epochs.read import read_epochs
from base.agents.history.checkpoint import CheckpointReadError
from base.agents.history.checkpoint_segment import checkpoint_quote_exists
from base.agents.history.native_source import (
    has_native_quote_block,
    native_message_identity,
    native_source_times,
)
from base.agents.history.transcript_timeline import record_quote_coordinates
from base.agents.messages.quote import Quote, QuoteV2, RuntimeQuoteEvidence
from base.agents.runtime_events import reader
from base.agents.runtime_events.model import key_bytes
from base.agents.to_user.delivery.store import delivery_mode
from base.api_contracts.agent_contract import AgentStatus
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.rows import query_one
from gateway.http.config import (
    GatewayAppState,
    gateway_config,
    gateway_rpc,
    gateway_state,
    state_as,
)
from gateway.message_admission.legacy_quote import validate_legacy_quote
from ops.agents import get_agent_status
from ops.cluster.rpc import ClusterOpFailed, ClusterOpUnreachable
from ops.rpc_schemas import (
    HarnessTimelineReadRequest,
    HarnessTimelineWindow,
    RecordQuoteEvidence,
    RecordUnreadable,
)


class _Placement(BaseModel):
    machine: str
    harness: str | None


@dataclass(frozen=True, slots=True)
class _AdmissionContext:
    machine: str
    harness: str
    epochs: list[HarnessEpoch]


def _admission_context(request: Request, agent_id: int) -> _AdmissionContext:
    with gateway_state(request).db_pool.connection() as conn:
        placement = query_one(
            conn, _Placement, "SELECT machine, harness FROM agents_meta WHERE id = %s", (agent_id,)
        )
        if placement is None:
            raise HTTPException(404, "Agent not found")
        harness = placement.harness or "meiva"
        epochs = usable_epochs(read_epochs(conn, agent_id), harness)
    return _AdmissionContext(placement.machine, harness, epochs)


def _contains_native_source(
    messages: list[BaseMessage], quote: Quote, epoch: NativeEpochSlice | None
) -> bool:
    block = quote.source_block_idx
    if block is None:
        return False
    times = native_source_times(messages) if epoch is not None else {}
    stamps = dict(zip(times, effective_native_stamps(list(times.values())), strict=True))
    for index, message in enumerate(messages):
        identity = native_message_identity(message)
        if quote.source_message_id is not None and identity.message_id != quote.source_message_id:
            continue
        if quote.source_inbound_id is not None and identity.inbound_id != quote.source_inbound_id:
            continue
        if epoch is not None and not epoch.holds(stamps.get(index)):
            continue
        if has_native_quote_block(message, block):
            return True
    return False


def _native_source_exists(
    request: Request, agent_id: int, quote: Quote, context: _AdmissionContext
) -> bool:
    epoch = native_slice_of(context.epochs, context.epochs[-1].seq) if context.epochs else None
    return checkpoint_quote_exists(
        gateway_state(request).db,
        agent_id,
        lambda messages: _contains_native_source(messages, quote, epoch),
    )


def _record_epoch_scope(context: _AdmissionContext) -> tuple[int | None, datetime | None]:
    current = context.epochs[-1] if context.epochs else None
    earlier = [epoch for epoch in context.epochs[:-1] if epoch.harness == context.harness]
    floor = current.source_start if current is not None else None
    if floor is None:
        floor = max(
            (epoch.source_end for epoch in earlier if epoch.source_end is not None), default=None
        )
    return floor, current.started_at if current and earlier and floor is None else None


async def _record_evidence(
    request: Request, machine: str, read: HarnessTimelineReadRequest
) -> RecordQuoteEvidence:
    try:
        result = await gateway_rpc(request).dispatch_to_machine(
            gateway_state(request).db,
            target_machine=machine,
            kind="harness_timeline_read",
            payload=read.wire_payload(),
            timeout_s=gateway_config(request).timeline_read_timeout_seconds,
            retries=0,
        )
    except ClusterOpUnreachable as exc:
        raise HTTPException(503, "Quote source machine is unavailable") from exc
    except ClusterOpFailed as exc:
        raise HTTPException(503, "Quote source identity reader is unavailable") from exc
    try:
        window = HarnessTimelineWindow.model_validate(result)
    except ValidationError as exc:
        raise HTTPException(502, "Invalid quote source evidence") from exc
    if not window.quote_applied or window.unreadable in (
        RecordUnreadable.FILE_MISSING,
        RecordUnreadable.UNDECODABLE,
    ):
        raise HTTPException(503, "Quote source identity reader is unavailable")
    source = window.quote_evidence
    if source is None or (source.identity, source.inbound_id) != (
        read.quote_identity,
        read.quote_inbound_id,
    ):
        raise HTTPException(422, "Quote source does not exist in this conversation")
    return source


async def _validate_record_identity(
    request: Request,
    agent_id: int,
    quote: Quote,
    identity: str,
    context: _AdmissionContext,
) -> None:
    coordinates = record_quote_coordinates(identity)
    if (
        coordinates is None
        or quote.source_block_idx is not None
        or (quote.source_inbound_id is not None and quote.source_inbound_id >= 2**63)
    ):
        raise HTTPException(422, "Invalid quote source identity")
    floor, since = _record_epoch_scope(context)
    if floor is not None and coordinates.offset < floor:
        raise HTTPException(422, "Quotes from an earlier harness session are not supported")
    read = HarnessTimelineReadRequest(
        agent_id=agent_id,
        harness=context.harness,
        limit=1,
        explicit_visibility=False,
        delivery_mode=None,
        session_id=coordinates.session,
        quote_identity=identity,
        quote_inbound_id=quote.source_inbound_id,
    )
    source = await _record_evidence(request, context.machine, read)
    if since is not None:
        stamp = moment_of(source.created_at)
        if stamp is None or stamp < since:
            raise HTTPException(422, "Quotes from an earlier harness session are not supported")
    if (
        source.activity_pending
        and await asyncio.to_thread(get_agent_status, gateway_state(request).db, agent_id)
        is AgentStatus.RUNNING
    ):
        raise HTTPException(422, "Quote source is still running")


async def validate_quote_source(request: Request, agent_id: int, quote: Quote | None) -> None:
    if quote is None:
        return
    if quote.source_agent_id != agent_id:
        raise HTTPException(422, "Quotes must come from the current conversation")
    context = await asyncio.to_thread(_admission_context, request, agent_id)
    if (
        context.harness == "meiva"
        and quote.source_block_idx is not None
        and (quote.source_message_id is not None or quote.source_inbound_id is not None)
    ):
        try:
            exists = await asyncio.to_thread(
                _native_source_exists, request, agent_id, quote, context
            )
        except CheckpointReadError as exc:
            raise HTTPException(503, "Quote source history is unavailable") from exc
        if not exists:
            raise HTTPException(422, "Quote source does not exist in this conversation")
        return
    if (
        context.harness != "meiva"
        and (identity := quote.source_message_id)
        and identity.startswith("record:v1:")
    ):
        await _validate_record_identity(request, agent_id, quote, identity, context)
        return
    await validate_legacy_quote(
        request, agent_id, quote, harness=context.harness, machine=context.machine
    )


type ResolveRuntimeQuote = Callable[
    [Request, reader.EventRow, dict[UUID, reader.RecordBinding], UserDeliveryMode],
    Awaitable[RuntimeQuoteEvidence],
]


class RuntimeQuoteAppState(GatewayAppState):
    resolve_runtime_quote_body: ResolveRuntimeQuote


def _quote_snapshot(
    request: Request, agent: int, quote: QuoteV2
) -> tuple[reader.EventRow, dict[UUID, reader.RecordBinding], UserDeliveryMode]:
    with gateway_state(request).db_pool.connection() as conn:
        _ = conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        row = reader.quote_event(
            conn, agent, key_bytes(quote.source_key), int(quote.seq) if quote.seq else None
        )
        if row is None:
            raise HTTPException(422, "Quote source is outside the current conversation scope")
        mode = delivery_mode(conn, agent, gateway_config(request).user_delivery_mode)
        return row, reader.record_bindings(conn, [row]), mode


async def resolve_runtime_quote(request: Request, agent: int, quote: QuoteV2) -> Quote:
    row, bindings, mode = await asyncio.to_thread(_quote_snapshot, request, agent, quote)
    evidence = await state_as(request, RuntimeQuoteAppState).resolve_runtime_quote_body(
        request, row, bindings, mode
    )
    if evidence.state in {RuntimeBodyState.EXPIRED, RuntimeBodyState.WITHDRAWN}:
        raise HTTPException(410, "Quote source has been withdrawn")
    if evidence.text is None:
        raise HTTPException(503, "Quote source is temporarily unavailable")
    if evidence.running or " ".join(quote.selection.split()) not in " ".join(evidence.text.split()):
        raise HTTPException(422, "Selected text does not match an eligible source")
    return Quote(
        source_agent_id=agent,
        source_item_id=quote.source_key,
        source_seq=str(row.seq),
        author=evidence.author,
        created_at=evidence.created_at,
        text=quote.selection,
    )
