from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime

import psycopg
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from langchain_core.messages import AIMessage, BaseMessage
from psycopg_pool import ConnectionPool

from base.agents.history.checkpoint import (
    CheckpointReadError,
    load_checkpoint_messages,
    load_checkpoint_messages_by_trace,
)
from base.agents.history.context_breakdown import latest_request_breakdown
from base.agents.history.context_response import (
    ContextBreakdownResponse,
    context_breakdown_response,
)
from base.agents.inbox.attention.model import AttentionPolicy
from base.agents.inbox.attention.store import remind_if_due
from base.agents.inbox.chat_delivery import ClientMessageConflictError, claim_fresh_chat_key
from base.agents.inbox.rows import list_pending_inbounds
from base.agents.messages.envelope import sender_class
from base.agents.messages.inbound import BROWSER_SEND_ID_KEY, InboundKind, payload_browser_send_id
from base.agents.messages.inbound_images import inbound_image_urls, inbound_upload_files
from base.agents.messages.inbound_provenance import InboundProvenance, is_human_message
from base.agents.messages.quote import QuoteV2, payload_quote
from base.agents.model.harness_models import resolve_harness_catalog_model
from base.agents.model.model_overrides import agent_overrides
from base.api_contracts.agent_contract import harness_capabilities
from base.config.service_read import ConfigAuthority
from base.daemon.schedules.completion_notices import (
    CompletionNotice,
    current_default_completion_notice_policy,
    delivery_required_for_agent,
)
from base.db import agent_exists
from base.db.rows import query_one
from base.host.boundary.json_values import is_object_dict
from gateway.agents.eval_guard import deny_isolated_result_read
from gateway.agents.inbound_provenance import request_inbound_provenance
from gateway.agents.schemas import (
    AgentMessageEnqueued,
    AgentMessagesResponse,
    LastMessageResponse,
    PendingInbound,
    SystemNoteIn,
    TokenUsageResponse,
    TraceCheckpointMessagesResponse,
)
from gateway.agents.system_note import system_note_blocking as system_note_blocking
from gateway.http.config import gateway_clock, gateway_config, gateway_state
from gateway.http.model_catalog import request_default_model, require_model_catalog
from gateway.message_admission.harness import agent_harness
from gateway.message_admission.quote_source import resolve_runtime_quote, validate_quote_source
from ops import lifecycle as _ops
from ops.agents import get_agent_status
from ops.lifecycle.delivery import deliver_chat_inbound, reconcile_chat_delivery
from ops.rpc_schemas import AgentMessageIn

router = APIRouter()
_log = logging.getLogger(__name__)


_MAX_MESSAGE_CONTENT_BYTES = 1_048_576


def _message_content_size_bytes(content: str) -> int:
    return len(content.encode("utf-8"))


# meiva:note
# The harness and stored config maps of an agent; `harness` is NULL on rows born before the column existed.
@dataclass(frozen=True)
class _AgentConfigRow:
    harness: str | None
    config_overlay: object
    birth_config: object


def scoped_message_key(request: Request, key: str) -> str:

    from base.api_contracts.idempotency import chat_message_key
    from gateway.http.auth.request_principal import PrincipalScopeError, keyed_principal

    try:
        keyed_principal(request, key)
        return chat_message_key(key)
    except (PrincipalScopeError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


class GatewayMessageIn(AgentMessageIn):
    quote_v2: QuoteV2 | None = None


async def _quoted_message(
    request: Request, agent_id: int, body: GatewayMessageIn
) -> AgentMessageIn:
    if body.quote_v2 is None:
        return body
    if body.quote is not None:
        raise HTTPException(422, "Send either quote or quote_v2")
    await asyncio.to_thread(deny_isolated_result_read, request)
    quote = await resolve_runtime_quote(request, agent_id, body.quote_v2)
    return body.model_copy(update={"quote": quote})


def _message_payload(body: AgentMessageIn, key: str | None) -> dict[str, object] | None:
    from base.api_contracts.idempotency import browser_send_id

    result: dict[str, object] = {}
    if body.quote is not None:
        result["quote"] = body.quote.model_dump()
    send_id = browser_send_id(key)
    if send_id is not None and body.source == "user":
        result[BROWSER_SEND_ID_KEY] = send_id
    return result or None


def _completion_delivery_required(
    agent_id: int,
    notice: CompletionNotice,
    pool: ConnectionPool,
    *,
    authority: ConfigAuthority,
) -> bool:

    with pool.connection() as conn:
        required = delivery_required_for_agent(
            conn,
            agent_id,
            notice,
            current_default_completion_notice_policy(authority),
        )
        conn.commit()
    return required


@router.post(
    "/api/agents/{agent_id}/messages",
    status_code=201,
    description="Deliver a plain-text chat inbound to the specified agent.\n\n`content` is a non-empty plain string. File and image attachments are sent via\n`POST /api/keyed/v1/agents/{agent_id}/uploads`.\n\nThe committed inbound wakes the agent on its home runner. An optional\n`Idempotency-Key` (always sent with `Idempotency-Scope: principal-v1`) is\nstored transactionally with the inbound; same-key retries return the same\n`inbound_id` and mismatched key reuse fails 409.\n\n404: agent_id does not exist (AgentNotFound -> handler returns 404 + reason).\n409: the key already identifies a different agent/body/source.\n413: message content exceeds the 1 MiB transport limit.\n422: invalid content or a key without the principal-v1 scope header.",
)
async def post_agent_message(
    agent_id: int,
    body: GatewayMessageIn,
    request: Request,
    idempotency_key: str | None = Header(
        default=None, alias="Idempotency-Key", min_length=1, max_length=128
    ),
) -> AgentMessageEnqueued:

    accepted_body = await _quoted_message(request, agent_id, body)
    provenance = request_inbound_provenance(request)
    payload = _message_payload(accepted_body, idempotency_key)
    if idempotency_key is not None:
        idempotency_key = scoped_message_key(request, idempotency_key)
    if _message_content_size_bytes(body.content) > _MAX_MESSAGE_CONTENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                "message content exceeds the 1 MiB limit; write large content "
                "to a file and send the file path instead"
            ),
        )

    await asyncio.to_thread(get_agent_status, gateway_state(request).db, agent_id)
    if idempotency_key is not None:
        try:
            existing = await reconcile_chat_delivery(
                gateway_state(request).db_pool,
                gateway_state(request).db,
                gateway_state(request).bus,
                agent_id,
                client_message_id=idempotency_key,
                content=body.content,
                source=body.source,
                payload=payload,
            )
        except ClientMessageConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if existing is not None:
            return AgentMessageEnqueued(
                status=existing.status, inbound_id=existing.inbound_id, duplicate=True
            )
    if body.quote is not None:
        await asyncio.to_thread(deny_isolated_result_read, request)
    if body.quote_v2 is None:
        await validate_quote_source(request, agent_id, body.quote)
    if body.completion_notice:
        notice = CompletionNotice(source=body.source, content=body.content)
        if not await asyncio.to_thread(
            _completion_delivery_required,
            agent_id,
            notice,
            gateway_state(request).db_pool,
            authority=gateway_state(request).config_authority,
        ):
            return AgentMessageEnqueued(
                status=await asyncio.to_thread(
                    get_agent_status, gateway_state(request).db, agent_id
                ),
                inbound_id=None,
            )
    try:
        delivery = await deliver_chat_inbound(
            gateway_state(request).db_pool,
            gateway_state(request).db,
            gateway_state(request).bus,
            agent_id,
            prepare=_with_attention_reminder(
                body.content,
                agent_id=agent_id,
                source=body.source,
                provenance=provenance,
                policy=gateway_config(request).attention,
                now=gateway_clock(request).now(),
                client_message_id=idempotency_key,
            ),
            source=body.source,
            payload=payload,
            client_message_id=idempotency_key,
            provenance=provenance,
        )
    except ClientMessageConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return AgentMessageEnqueued(status=delivery.status, inbound_id=delivery.inbound_id)


# meiva:link base/agents/inbox/attention/README.md
def _with_attention_reminder(
    content: str,
    *,
    agent_id: int,
    source: str,
    provenance: InboundProvenance | None,
    policy: AttentionPolicy,
    now: datetime,
    client_message_id: str | None,
) -> Callable[[psycopg.Connection], str]:
    def prepare(conn: psycopg.Connection) -> str:
        if client_message_id is not None and not claim_fresh_chat_key(conn, client_message_id):
            return content
        if is_human_message(source, provenance):
            _ = remind_if_due(conn, agent_id=agent_id, now=now, policy=policy)
        return content

    return prepare


@router.post(
    "/api/agents/{agent_id}/system-note",
    status_code=201,
    description="Deliver a framework system note to the specified agent.\n\nThe note is queued as a kind='system_note' inbound; the agent's claim\nrenders it as a system note (system_marker, NoteTag `body.note_tag`) in\nits timeline — no Agent prefix, no peer timestamp — instead of peer chat.\n\n`body.wake` controls whether the gateway wakes an idle recipient.\n\nA required Idempotency-Key names one logical note, including its\nwake policy. Replays return the original inbound id and repair\nits wake tail; changed requests conflict (409). The inbound remains kind='system_note'.\n\n404: agent_id does not exist. 413: content exceeds the 1 MiB transport\nlimit. 422: note_tag is not a NoteTag value, or source is not a legal\nenvelope source.",
)
async def post_agent_system_note(
    agent_id: int,
    body: SystemNoteIn,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
) -> AgentMessageEnqueued:

    if len(body.content.encode("utf-8")) > _MAX_MESSAGE_CONTENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                "system note content exceeds the 1 MiB limit; write large content "
                "to a file and send the file path instead"
            ),
        )
    from gateway.http.auth.request_principal import PrincipalScopeError, request_key

    try:
        idempotency_key = request_key(
            request,
            idempotency_key,
            method="POST",
            path=f"/api/agents/{agent_id}/system-note",
        )
    except PrincipalScopeError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    await asyncio.to_thread(get_agent_status, gateway_state(request).db, agent_id)
    inbound_id = await asyncio.to_thread(
        system_note_blocking,
        gateway_state(request).db,
        gateway_state(request).bus,
        gateway_state(request).db_pool,
        agent_id,
        body.content,
        body.source,
        body.note_tag,
        request_inbound_provenance(request),
        client_message_id=idempotency_key,
        wake=body.wake,
    )

    note_kind = InboundKind.SYSTEM_NOTE
    await _ops.publish_inbound_arrived(
        gateway_state(request).bus, agent_id, inbound_id, note_kind, body.source, body.content
    )
    status = await asyncio.to_thread(get_agent_status, gateway_state(request).db, agent_id)
    return AgentMessageEnqueued(status=status, inbound_id=inbound_id)


@router.post(
    "/api/agents/{agent_id}/messages/reconcile",
    description="Resolve a timed-out POST and heal its still-pending delivery tail.",
)
async def reconcile_agent_message(
    agent_id: int,
    body: GatewayMessageIn,
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=128),
) -> AgentMessageEnqueued:

    accepted_body = await _quoted_message(request, agent_id, body)
    payload = _message_payload(accepted_body, idempotency_key)
    idempotency_key = scoped_message_key(request, idempotency_key)
    if _message_content_size_bytes(body.content) > _MAX_MESSAGE_CONTENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(
                "message content exceeds the 1 MiB limit; write large content "
                "to a file and send the file path instead"
            ),
        )
    await asyncio.to_thread(get_agent_status, gateway_state(request).db, agent_id)
    try:
        delivery = await reconcile_chat_delivery(
            gateway_state(request).db_pool,
            gateway_state(request).db,
            gateway_state(request).bus,
            agent_id,
            client_message_id=idempotency_key,
            content=body.content,
            source=body.source,
            payload=payload,
        )
    except ClientMessageConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if delivery is None:
        raise HTTPException(status_code=404, detail="client message not committed")
    return AgentMessageEnqueued(status=delivery.status, inbound_id=delivery.inbound_id)


@router.get(
    "/api/agents/{agent_id}/messages",
    dependencies=[Depends(deny_isolated_result_read)],
    description="Raw state.messages for one agent — the data layer beneath the\nrendered GET .../timeline view. Consumers (ops scripts / other agents /\nevals) get each message as a LangChain BaseMessage `model_dump()`\n(type / content / tool_calls / id / additional_kwargs / ...) rather than\nthe per-block TimelineItem rendering.\n\nSame path as `POST /api/agents/{id}/messages` but different method: the\nPOST enqueues a new chat inbound for delivery; this GET reads back the\nfull conversation history.\n\nWindowing is an absolute-integer-index analog of the timeline's tail-window\nmode (the timeline cursor is an `item_id` string + `has_more`; here the\ncursor is an absolute index into `state.messages`). No `limit` returns the\nconfigured default window (``display.messages_default_limit`` — 100 by\ndefault); `before=<index>` without a limit returns that window immediately\nbefore the exclusive cursor. An explicit `limit` (1..10000)\npreserves the requested page size. `messages[i]` corresponds to\n`state.messages[start_index + i]`; `msg_count` is the total length, and\n`has_more` tells the caller whether `start_index` can be supplied as the\nnext `before` cursor for an older page.\n\n404: agent_id does not exist (same precondition as the timeline GET).\n503: the checkpoint store could not be read — a programmatic data endpoint\n    does not disguise a read failure as an empty history; the caller retries\n    or checks store health.",
)
def get_agent_messages(
    agent_id: int,
    request: Request,
    limit: int | None = Query(default=None, ge=1, le=10000),
    before: int | None = Query(default=None, ge=0),
) -> AgentMessagesResponse:

    with gateway_state(request).db_pool.connection() as conn:
        if not agent_exists(conn, agent_id):
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    try:
        messages = load_checkpoint_messages(gateway_state(request).db, agent_id)
    except CheckpointReadError as exc:
        _log.warning("messages endpoint: checkpoint read failed for agent %s: %r", agent_id, exc)
        raise HTTPException(
            status_code=503, detail="checkpoint read failed; retry or check store health"
        ) from exc
    msg_count = len(messages)

    end = msg_count if before is None else min(before, msg_count)
    effective_limit = (
        limit if limit is not None else gateway_config(request).display.messages_default_limit
    )
    start = max(0, end - effective_limit)
    window = messages[start:end]
    return AgentMessagesResponse(
        messages=[msg.model_dump() for msg in window],
        msg_count=msg_count,
        start_index=start,
        has_more=start > 0,
    )


@router.get(
    "/api/agents/{agent_id}/traces/{trace_id}/messages",
    dependencies=[Depends(deny_isolated_result_read)],
    description="Full turn content for one OTel trace, resolved on demand from checkpoints.\n\nTrace v2 content-retrieval path: spans carry metadata only (task #792), so\nclicking an LM span needs this endpoint to bring back the turn's complete\nmessages — system prompt included (the checkpoint's `messages` channel is\nthe whole conversation, not a window).\n\n`pruned` semantics: the checkpoint link is written by the agent after each\nturn (`checkpoints.metadata.trace_id`). Checkpoints are never deleted, so\na trace id that resolves to nothing means no checkpoint carries it (the\nlink itself may predate the feature or the turn committed no checkpoint);\nthe response is then pruned=true with an empty list, which the caller\nrenders as absent content rather than an error.\n\n404: agent_id does not exist. 503: checkpoint store read failed.",
)
def get_trace_checkpoint_messages(
    agent_id: int, trace_id: str, request: Request
) -> TraceCheckpointMessagesResponse:

    db = gateway_state(request).db
    with gateway_state(request).db_pool.connection() as conn:
        if not agent_exists(conn, agent_id):
            raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    try:
        checkpoint_id, messages = load_checkpoint_messages_by_trace(db, agent_id, trace_id)
    except CheckpointReadError as exc:
        _log.warning(
            "trace messages endpoint: checkpoint read failed for agent %s trace %s: %r",
            agent_id,
            trace_id,
            exc,
        )
        raise HTTPException(
            status_code=503, detail="checkpoint read failed; retry or check store health"
        ) from exc
    return TraceCheckpointMessagesResponse(
        trace_id=trace_id,
        agent_id=agent_id,
        checkpoint_id=checkpoint_id,
        pruned=checkpoint_id is None,
        messages=[msg.model_dump() for msg in messages],
    )


@router.get(
    "/api/agents/{agent_id}/last-message",
    dependencies=[Depends(deny_isolated_result_read)],
    description="Return the text of the last AI message for an agent.\n\nA non-isolated agent in the same cluster can query any other agent; an\neval-isolated caller is denied before this result can become a replay leak.\n\nReturns ``text=None`` when the agent has no AI message with text\ncontent yet.\n\nReads ``agents_meta.last_message_text`` — a column the agent process\nwrites after each LLM turn that produced text and that survives compact\n(which replaces the entire checkpoint), so this read never touches the\ncheckpoint.",
)
def get_last_message(
    agent_id: int,
    request: Request,
    caller: str = Query(..., description="Caller identifier, e.g. 'agent:240'"),
) -> LastMessageResponse:

    del caller
    with gateway_state(request).db_pool.connection() as conn, conn.cursor() as cur:
        cur.execute("SELECT last_message_text FROM agents_meta WHERE id = %s", (agent_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail=f"agent {agent_id} not found")
    return LastMessageResponse(text=row[0] or None)


@router.get(
    "/api/agents/{agent_id}/pending",
    dependencies=[Depends(deny_isolated_result_read)],
    description="Chat inbounds still queued for the agent, oldest first. The web UI shows them\nin a compact strip above the composer. Native chats leave the strip when\nclaimed. External-harness chats stay visible until provider acceptance moves\nthem to the timeline or delivery uncertainty is recorded. A multimodal\nmessage carries its image reference urls (`images`) so the strip can\nrender thumbnails before delivery. Each row also carries `sender`, the\nclosed category of its `source` tag (user / agent / automation / system),\nso a client selects human-originated rows without parsing the tag.\n\nReturns an empty list for a nonexistent agent.",
)
def get_pending_messages(agent_id: int, request: Request) -> list[PendingInbound]:

    with gateway_state(request).db_pool.connection() as conn:
        rows = list_pending_inbounds(conn, agent_id)
    return [
        PendingInbound(
            id=r.id,
            source=r.source,
            sender=sender_class(r.source),
            content=r.content,
            images=inbound_image_urls(agent_id, r.payload),
            files=inbound_upload_files(agent_id, r.payload),
            quote=payload_quote(r.payload),
            browser_send_id=payload_browser_send_id(r.payload),
            created_at=r.created_at,
        )
        for r in rows
    ]


@router.get(
    "/api/agents/{agent_id}/token-usage",
    description="The agent's most recent LLM call token usage. `input_tokens` is\ncontext-window occupancy; `max_input_tokens` is the model's context\nwindow ceiling so the frontend can render \"context: 26k/1M tokens\".\nWhen the frontend switches to an existing agent, it uses this endpoint\nto fetch the historical latest value to initialize the token counter\nUI — the SSE `token_usage` event is fire-and-forget without persistence,\nand the previous value is not available without switching to.\n\nReturns (0, 0, 0) on a checkpoint read failure — the intentional\nfail-fast boundary: the read failure is caught here (the SSE\ntoken_usage push refreshes the UI later), but the reverse scan over\nthe loaded messages runs unguarded so a bug surfaces normally rather\nthan being masked as 0/0.",
)
def get_token_usage(agent_id: int, request: Request) -> TokenUsageResponse:
    with gateway_state(request).db_pool.connection() as conn:
        harness = agent_harness(conn, agent_id)
    if not harness_capabilities(harness).has_context_meter:
        messages: list[BaseMessage] = []
    else:
        try:
            messages = load_checkpoint_messages(gateway_state(request).db, agent_id)
        except CheckpointReadError as exc:
            _log.warning(
                "token-usage: checkpoint read failed for agent %s, returning 0/0/0: %r",
                agent_id,
                exc,
            )
            messages = []
    return token_usage_response(agent_id, request, messages)


# meiva:note
# The model an agent's config overlay pins, or None when it pins none.
def _pinned_model(config_overlay: dict[str, object] | None) -> str | None:
    pinned = config_overlay.get("llm_model") if config_overlay else None
    if not pinned:
        return None
    if not isinstance(pinned, str):
        raise TypeError("config_overlay llm_model must be a string")
    return pinned


def _token_usage_thresholds(agent_id: int, request: Request) -> tuple[int, int, int]:
    from base.lm.context_budget import UnknownModelWindowError, resolve_context_budget

    catalog = require_model_catalog(request)
    try:
        with gateway_state(request).db_pool.connection() as conn:
            row = query_one(
                conn,
                _AgentConfigRow,
                "SELECT harness, config_overlay, birth_config FROM agents_meta WHERE id = %s",
                (agent_id,),
            )
        overlay = row.config_overlay if row and is_object_dict(row.config_overlay) else None
        birth = row.birth_config if row and is_object_dict(row.birth_config) else None
        model = _pinned_model(overlay) or gateway_config(request).models.llm_model
        if model and row is not None and (row.harness or "meiva") != "meiva":
            model = resolve_harness_catalog_model(model, catalog.models)
        if not model:
            return 0, 0, 0
        budget = resolve_context_budget(
            model, catalog=catalog, overrides=agent_overrides(overlay or None, birth)
        )
        return budget.max_context_tokens, budget.soft_compact_tokens, budget.hard_compact_tokens
    except UnknownModelWindowError as exc:
        _log.warning("token-usage: %s", exc)
    except Exception as exc:
        _log.warning("token-usage: config_overlay read failed for agent %s: %r", agent_id, exc)
    return 0, 0, 0


def token_usage_response(
    agent_id: int, request: Request, messages: Sequence[BaseMessage]
) -> TokenUsageResponse:
    max_input_tokens, soft_compact_tokens, hard_compact_tokens = _token_usage_thresholds(
        agent_id, request
    )

    for msg in reversed(messages):
        if isinstance(msg, AIMessage):
            usage = msg.usage_metadata
            if usage:
                from base.lm.reasoning import extract_reasoning_tokens

                return TokenUsageResponse(
                    input_tokens=usage["input_tokens"],
                    output_tokens=usage["output_tokens"],
                    reasoning_tokens=extract_reasoning_tokens(
                        usage, content=getattr(msg, "content", None)
                    ),
                    max_input_tokens=max_input_tokens,
                    soft_compact_tokens=soft_compact_tokens,
                    hard_compact_tokens=hard_compact_tokens,
                )
    return TokenUsageResponse(
        input_tokens=0,
        output_tokens=0,
        max_input_tokens=max_input_tokens,
        soft_compact_tokens=soft_compact_tokens,
        hard_compact_tokens=hard_compact_tokens,
    )


@router.get(
    "/api/agents/{agent_id}/context-breakdown",
    description="How the agent's context window is spent, for the composer's breakdown\npanel (lazy-loaded on expand).\n\nThe breakdown of the latest LLM request's input: each message's tokens anchored to the\nprovider's reported `input_tokens` (`base/agents/history/message_tokens.py`), buckets summed\nfrom them, only the inside of a message split by an estimator. Pure view logic\n(`base/agents/history/context_breakdown.py`) — one checkpoint read, no kernel/agent involvement.\nA checkpoint read failure / no checkpoint / no LLM request yet yields an empty breakdown\nwith zeroed totals (same tolerance as token-usage: the panel re-opens fine later).",
)
def get_context_breakdown(agent_id: int, request: Request) -> ContextBreakdownResponse:
    with gateway_state(request).db_pool.connection() as conn:
        harness = agent_harness(conn, agent_id)
    if not harness_capabilities(harness).has_context_meter:
        messages: list[BaseMessage] = []
    else:
        try:
            messages = load_checkpoint_messages(gateway_state(request).db, agent_id)
        except CheckpointReadError as exc:
            _log.warning(
                "context-breakdown: checkpoint read failed for agent %s, returning empty: %r",
                agent_id,
                exc,
            )
            messages = []
    return context_breakdown_response(
        gateway_state(request).db_pool,
        agent_id,
        latest_request_breakdown(messages),
        catalog=require_model_catalog(request),
        default_model=request_default_model(request),
    )
