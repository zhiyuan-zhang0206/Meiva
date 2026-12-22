"""The shared encoder for live commits and on-demand MH record evidence."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage

from base.agents.messages.reply_intent import evaluate_assistant_payload_visibility
from base.api_contracts.harness.arp.jsonl import (
    CommittedInput,
    CommittedTurn,
    ContextReading,
    RecordBatch,
    RecordRequest,
    TurnRef,
    input_uuid,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_mapping, object_sequence
from base.lm.pricing import PriceBook
from base.lm.pricing.archive import load_archive
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
)
from base.paths import harness_root
from meiva_harness.agent.runtime.meiva_harness.checkpoint_messages import as_messages
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    read_meiva_harness_checkpoint,
)
from meiva_harness.history.live_items import record_items
from meiva_harness.lm.attach.context_budget import latest_input_tokens
from meiva_harness.lm.content import message_addl_kwargs
from meiva_harness.storage.record import (
    HARNESS_DB_FILENAME,
    consumed_inputs_for_checkpoint,
    stop_seal_interrupted,
)
from meiva_harness.storage.record_usage import committed_usage
from meiva_harness.storage.schema import MEIVA_HARNESS_DB


def database_path(meiva_home: Path, agent: UUID) -> Path:
    return harness_root(meiva_home) / "state" / "agents" / str(agent) / HARNESS_DB_FILENAME


def _turn_messages(
    messages: list[BaseMessage], inputs: tuple[CommittedInput, ...]
) -> Iterator[tuple[int | None, BaseMessage]]:
    inboxes = {item.inbox_id for item in inputs}
    inbox: int | None = None
    included = not inboxes
    for message in messages:
        boundary = message_addl_kwargs(message).get("meiva_inbound_id")
        if type(boundary) is int:
            inbox = boundary
            included = boundary in inboxes
        if included:
            yield inbox if inboxes else None, message


def read_committed_turn(
    conn: Connection, session_id: str, checkpoint_id: str
) -> CommittedTurn | None:
    checkpoint = read_meiva_harness_checkpoint(
        conn, thread_id=session_id, checkpoint_id=checkpoint_id
    )
    if checkpoint is None:
        return None
    raw = object_mapping(checkpoint.metadata).get(MEIVA_HARNESS_CHECKPOINT_METADATA)
    if raw is None:
        return None
    seal = CheckpointSeal.model_validate(raw)
    if not seal.final:
        return None
    if str(seal.agent_id) != session_id:
        raise ValueError("Final checkpoint belongs to a different agent thread")
    entries = consumed_inputs_for_checkpoint(conn, checkpoint)
    inputs = tuple(
        CommittedInput(input_key=key, input_uuid=UUID(input_uuid(key)), inbox_id=inbox_id)
        for key, inbox_id in entries
    )
    values = object_mapping(checkpoint.checkpoint["channel_values"])
    messages = as_messages(values["messages"]) if "messages" in values else []
    current = tuple(_turn_messages(messages, inputs))
    interrupted = stop_seal_interrupted(seal)
    selected, reply = _timeline_evidence(
        messages,
        {item.inbox_id for item in inputs},
        include_prefix=_owns_prefix(messages, {item.inbox_id for item in inputs}),
        interrupted=interrupted,
    )
    ended = datetime.fromisoformat(checkpoint.checkpoint["ts"])
    used = latest_input_tokens(messages)
    return CommittedTurn(
        ref=TurnRef(session_id=session_id, turn_id=str(seal.turn), checkpoint_id=checkpoint_id),
        status="interrupted" if interrupted else "completed",
        started_at=min((verdict.attempt.claimed_at for verdict in seal.verdicts), default=None),
        ended_at=ended,
        inputs=inputs,
        reply=reply,
        items=selected,
        usage=committed_usage(
            current,
            session_id=session_id,
            ended_at=ended,
            vendor=PriceBook(load_archive(), {}).vendor,
        ),
        context=None
        if used is None
        else ContextReading(used_tokens=used, window_tokens=seal.context_window),
    )


def _owns_prefix(messages: list[BaseMessage], inbox_ids: set[int | None]) -> bool:
    """Whether what stands before the turn's first input is the turn's own.

    It is an earlier turn's once a reply or another turn's input precedes that input. A turn
    whose inputs were all compacted away owns what the compaction left."""
    earlier = False
    for message in messages:
        inbox = message_addl_kwargs(message).get("meiva_inbound_id")
        if type(inbox) is int and inbox in inbox_ids:
            return not earlier
        earlier = earlier or type(inbox) is int or isinstance(message, AIMessage)
    return True


def _timeline_evidence(
    messages: list[BaseMessage],
    inbox_ids: set[int | None],
    *,
    include_prefix: bool,
    interrupted: bool,
) -> tuple[tuple[TimelineItem, ...], str | None]:
    selected: list[TimelineItem] = []
    included = include_prefix
    for item in record_items(messages):
        if item.kind == "user_message":
            included = item.inbound_id in inbox_ids
        if included:
            selected.append(item)
    reply: str | None = None
    if not interrupted:
        for item in reversed(selected):
            if item.kind != "assistant_message" or item.activity_pending:
                continue
            vis = evaluate_assistant_payload_visibility(
                item.payload,
                reply_mode=item.reply_mode,
                non_human_wake=bool(item.non_human_wake),
                explicit_visibility=bool(item.explicit_visibility),
                source=item.source,
            )
            if vis.user_facing and vis.display_text.strip():
                reply = vis.display_text
                break
    return tuple(selected), reply


def _record_rows(conn: Connection, keys: tuple[str, ...]) -> Iterator[tuple[str, str]]:
    rows = object_sequence(
        conn.execute(
            "SELECT input_uuid, input_key, checkpoint_id FROM consumed_inputs "
            "WHERE input_uuid IN (SELECT value FROM json_each(?))",
            (json.dumps(tuple(input_uuid(key) for key in keys)),),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as derived, str() as key, str() as checkpoint):
                if key not in keys or input_uuid(key) != derived:
                    raise ValueError("Consumed input row contradicts its deterministic identity")
                yield key, checkpoint
            case _:
                raise ValueError("Malformed consumed input row")


def _batch(conn: Connection, request: RecordRequest) -> RecordBatch:
    consumed = dict(_record_rows(conn, request.input_keys))
    checkpoints = sorted({*consumed.values(), *(ref.checkpoint_id for ref in request.turn_refs)})
    turns = {
        checkpoint: turn
        for checkpoint in checkpoints
        if (turn := read_committed_turn(conn, str(request.thread_id), checkpoint)) is not None
    }
    _verify_membership(consumed, turns, request.turn_refs)
    return RecordBatch(
        version=2,
        type="record_batch",
        agent=request.agent,
        thread_id=request.thread_id,
        turns=tuple(turns.values()),
        consumed_without_final=tuple(
            key for key in request.input_keys if key in consumed and consumed[key] not in turns
        ),
        missing_input_keys=tuple(key for key in request.input_keys if key not in consumed),
        missing_turn_refs=tuple(ref for ref in request.turn_refs if ref.checkpoint_id not in turns),
    )


def _verify_membership(
    consumed: dict[str, str], turns: dict[str, CommittedTurn], refs: tuple[TurnRef, ...]
) -> None:
    for key, checkpoint in consumed.items():
        if checkpoint in turns and key not in turns[checkpoint].input_keys:
            raise ValueError("Consumed input belongs to a different checkpoint")
    for ref in refs:
        if (turn := turns.get(ref.checkpoint_id)) is not None and turn.ref != ref:
            raise ValueError("Checkpoint belongs to a different turn")


def read_records(request: RecordRequest) -> RecordBatch:
    database = database_path(request.meiva_home, request.agent)
    if not database.is_file():
        return RecordBatch(
            version=2,
            type="record_batch",
            agent=request.agent,
            thread_id=request.thread_id,
            turns=(),
            consumed_without_final=(),
            missing_input_keys=request.input_keys,
            missing_turn_refs=request.turn_refs,
        )
    with MEIVA_HARNESS_DB.read(database, timeout_s=5) as conn:
        batch = _batch(conn, request)
    batch.check_request(request)
    return batch
