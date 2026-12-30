"""The shared encoder for live commits and on-demand MH record evidence."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection, DatabaseError
from uuid import UUID

from langchain_core.messages import AIMessage, BaseMessage
from pydantic import TypeAdapter

from base.agents.messages.reply_intent import evaluate_assistant_payload_visibility
from base.api_contracts.harness import ForkThreadRequest, ForkThreadResult
from base.api_contracts.harness.arp.jsonl import (
    CommittedInput,
    CommittedTurn,
    ContextReading,
    RecordBatch,
    RecordRequest,
    TurnRef,
    UnreadableTurn,
    input_uuid,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.atomic_io import fsync_parent
from base.host.boundary.untyped import object_mapping, object_sequence
from base.host.private_storage import ensure_private_dir
from base.native_process.runtime_incarnation import (
    MEIVA_HARNESS_CHECKPOINT_METADATA,
    CheckpointSeal,
)
from base.paths import harness_root
from meiva_harness.agent.runtime.meiva_harness.checkpoint_messages import as_messages
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    compacted_message_windows,
    read_meiva_harness_checkpoint,
)
from meiva_harness.history.live_items import record_items
from meiva_harness.lm.content import message_addl_kwargs
from meiva_harness.messages.occupancy import last_input_tokens
from meiva_harness.storage.call_journal import CALL_JOURNAL_FILENAME, CallPage, journaled_calls
from meiva_harness.storage.record import (
    HARNESS_DB_FILENAME,
    consumed_inputs_for_checkpoint,
    stop_seal_interrupted,
)
from meiva_harness.storage.schema import MEIVA_HARNESS_DB


def database_path(meiva_home: Path, agent: UUID) -> Path:
    return harness_root(meiva_home) / "state" / "agents" / str(agent) / HARNESS_DB_FILENAME


def call_journal_path(meiva_home: Path, agent: UUID) -> Path:
    return database_path(meiva_home, agent).with_name(CALL_JOURNAL_FILENAME)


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
    entries = consumed_inputs_for_checkpoint(conn, checkpoint)
    inputs = tuple(
        CommittedInput(input_key=key, input_uuid=UUID(input_uuid(key)), inbox_id=inbox_id)
        for key, inbox_id in entries
    )
    values = object_mapping(checkpoint.checkpoint["channel_values"])
    messages = as_messages(values["messages"]) if "messages" in values else []
    interrupted = stop_seal_interrupted(seal)
    inbox_ids = {item.inbox_id for item in inputs}
    older = compacted_message_windows(conn, thread_id=session_id, checkpoint_id=checkpoint_id)
    timeline: list[TimelineItem] = []
    for window in older:
        timeline.extend(_timeline_evidence(window, inbox_ids))
    final_items = _timeline_evidence(messages, inbox_ids)
    timeline.extend(final_items)
    reply = None if interrupted else _visible_reply(final_items)
    ended = datetime.fromisoformat(checkpoint.checkpoint["ts"])
    used = last_input_tokens(messages)
    return CommittedTurn(
        ref=TurnRef(session_id=session_id, turn_id=str(seal.turn), checkpoint_id=checkpoint_id),
        status="interrupted" if interrupted else "completed",
        started_at=min((verdict.attempt.claimed_at for verdict in seal.verdicts), default=None),
        ended_at=ended,
        inputs=inputs,
        reply=reply,
        items=tuple(timeline),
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
    messages: list[BaseMessage], inbox_ids: set[int | None]
) -> list[TimelineItem]:
    selected: list[TimelineItem] = []
    included = _owns_prefix(messages, inbox_ids)
    for item in record_items(messages):
        if item.kind == "user_message":
            included = item.inbound_id in inbox_ids
        if included:
            selected.append(item)
    return selected


def _visible_reply(items: list[TimelineItem]) -> str | None:
    for item in reversed(items):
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
            return vis.display_text
    return None


def _record_rows(conn: Connection, keys: tuple[str, ...]) -> Iterator[tuple[str, str | None]]:
    """Each of `keys` that a turn took, with its checkpoint, or None when its row is damaged."""
    requested = {input_uuid(key): key for key in keys}
    rows = object_sequence(
        conn.execute(
            "SELECT input_uuid, input_key, checkpoint_id FROM consumed_inputs "
            "WHERE input_uuid IN (SELECT value FROM json_each(?))",
            (json.dumps(tuple(requested)),),
        ).fetchall()
    )
    for row in rows:
        match row:
            case (str() as derived, object() as stored, object() as checkpoint) if (
                derived in requested
            ):
                key = requested[derived]
                intact = stored == key and checkpoint != ""
                yield key, checkpoint if intact and isinstance(checkpoint, str) else None
            case _:
                raise ValueError("Malformed consumed input row")


def _turn_that_took(
    conn: Connection, thread_id: str, checkpoint: str, keys: tuple[str, ...]
) -> CommittedTurn | None:
    turn = read_committed_turn(conn, thread_id, checkpoint)
    if turn is not None and not set(keys) <= set(turn.input_keys):
        raise ValueError("Consumed input belongs to a different checkpoint")
    return turn


def _requested_turns(
    conn: Connection, request: RecordRequest, consumed: dict[str, str]
) -> tuple[dict[str, CommittedTurn], dict[str, UnreadableTurn]]:
    """The committed and the unreadable turns behind the request, by checkpoint."""
    referenced = {ref.checkpoint_id for ref in request.turn_refs}
    turns: dict[str, CommittedTurn] = {}
    unreadable: dict[str, UnreadableTurn] = {}
    for checkpoint in sorted({*consumed.values(), *referenced}):
        keys = tuple(key for key in request.input_keys if consumed.get(key) == checkpoint)
        try:
            turn = _turn_that_took(conn, request.thread_id, checkpoint, keys)
        except DatabaseError:
            # The file itself is damaged, so what it says of the other inputs proves nothing.
            raise
        except Exception as error:
            # Damaged content can fail in any part of its decoding. The rows of `consumed_inputs`
            # still tell which inputs this turn took, and that it took no other.
            if checkpoint in referenced:
                raise
            unreadable[checkpoint] = UnreadableTurn(
                checkpoint_id=checkpoint,
                input_keys=keys,
                # Its text can quote the conversation.
                detail=f"The checkpoint cannot be decoded ({type(error).__name__})",
            )
        else:
            if turn is not None:
                turns[checkpoint] = turn
    return turns, unreadable


def _batch(
    conn: Connection,
    request: RecordRequest,
    calls: CallPage,
) -> RecordBatch:
    rows = dict(_record_rows(conn, request.input_keys))
    consumed = {key: checkpoint for key, checkpoint in rows.items() if checkpoint is not None}
    turns, unreadable = _requested_turns(conn, request, consumed)
    _verify_refs(turns, request.turn_refs)
    found = turns.keys() | unreadable.keys()
    damaged_rows = tuple(
        UnreadableTurn(
            checkpoint_id=None,
            input_keys=(key,),
            detail="The row that names the turn of this input is damaged",
        )
        for key in request.input_keys
        if key in rows and key not in consumed
    )
    return RecordBatch(
        version=3,
        type="record_batch",
        agent=request.agent,
        thread_id=request.thread_id,
        turns=tuple(turns.values()),
        calls=calls.calls,
        unreadable_calls=calls.unreadable,
        next_seq=calls.next_seq,
        consumed_without_final=tuple(
            key for key in request.input_keys if key in consumed and consumed[key] not in found
        ),
        unreadable=(*unreadable.values(), *damaged_rows),
        missing_input_keys=tuple(key for key in request.input_keys if key not in rows),
        missing_turn_refs=tuple(ref for ref in request.turn_refs if ref.checkpoint_id not in turns),
    )


def _verify_refs(turns: dict[str, CommittedTurn], refs: tuple[TurnRef, ...]) -> None:
    for ref in refs:
        if (turn := turns.get(ref.checkpoint_id)) is not None and turn.ref != ref:
            raise ValueError("Checkpoint belongs to a different turn")


def _record_database(
    database: Path, request: RecordRequest
) -> AbstractContextManager[Connection | None]:
    if not (request.input_keys or request.turn_refs):
        return nullcontext(None)
    return MEIVA_HARNESS_DB.read_if_installed(database, timeout_s=5)


def read_records(request: RecordRequest) -> RecordBatch:
    database = database_path(request.meiva_home, request.agent)
    calls = journaled_calls(call_journal_path(request.meiva_home, request.agent), request.after_seq)
    with _record_database(database, request) as conn:
        if conn is None:
            return RecordBatch(
                version=3,
                type="record_batch",
                agent=request.agent,
                thread_id=request.thread_id,
                turns=(),
                calls=calls.calls,
                unreadable_calls=calls.unreadable,
                next_seq=calls.next_seq,
                consumed_without_final=(),
                unreadable=(),
                missing_input_keys=request.input_keys,
                missing_turn_refs=request.turn_refs,
            )
        batch = _batch(conn, request, calls)
    batch.check_request(request)
    return batch


_SQLITE_ROWS = TypeAdapter(list[tuple[object, ...]])


def _read_rows(conn: Connection, sql: str, thread_id: str) -> list[tuple[object, ...]]:
    return _SQLITE_ROWS.validate_python(conn.execute(sql, (thread_id,)).fetchall())


def fork_thread(request: ForkThreadRequest) -> ForkThreadResult:
    """Clone all LangGraph checkpoint rows for `source_thread_id` into a fresh target DB.

    Writes to a temp file in the target directory and atomically replaces it so a failure never
    leaves a partial DB and never mutates the source DB. `consumed_inputs` is intentionally omitted
    because the forked agent owns a fresh inbox sequence starting at 1.
    """
    source_db = database_path(request.meiva_home, request.source_agent)
    target_db = database_path(request.meiva_home, request.target_agent)
    if target_db.exists():
        raise ValueError(f"Fork target database already exists: {target_db}")
    with MEIVA_HARNESS_DB.read_if_installed(source_db, timeout_s=5) as src:
        if src is None:
            raise ValueError("Source agent has no Meiva Harness database")
        checkpoints = _read_rows(
            src,
            "SELECT checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata "
            "FROM meiva_harness_checkpoints WHERE thread_id = ? "
            "ORDER BY checkpoint_ns, checkpoint_id",
            request.source_thread_id,
        )
        if not checkpoints:
            raise ValueError("Source agent has no forkable Meiva checkpoint")
        blobs = _read_rows(
            src,
            "SELECT checkpoint_ns, channel, version, type, blob "
            "FROM meiva_harness_checkpoint_blobs WHERE thread_id = ?",
            request.source_thread_id,
        )
        writes = _read_rows(
            src,
            "SELECT checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob "
            "FROM meiva_harness_checkpoint_writes WHERE thread_id = ?",
            request.source_thread_id,
        )
    for directory in reversed(target_db.parents[:4]):
        _ = ensure_private_dir(directory)
    fd, tmp_name = tempfile.mkstemp(dir=target_db.parent, prefix=".fork-", suffix=".db")
    os.close(fd)
    tmp_db = Path(tmp_name)
    try:
        MEIVA_HARNESS_DB.ensure(tmp_db, darwin=request.darwin, timeout_s=5)
        with MEIVA_HARNESS_DB.write(tmp_db, darwin=request.darwin, timeout_s=5) as dst:
            target = request.target_thread_id
            _ = dst.executemany(
                "INSERT INTO meiva_harness_checkpoints "
                "(thread_id, checkpoint_ns, checkpoint_id, parent_checkpoint_id, type, checkpoint, metadata) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(target, *row) for row in checkpoints],
            )
            _ = dst.executemany(
                "INSERT INTO meiva_harness_checkpoint_blobs "
                "(thread_id, checkpoint_ns, channel, version, type, blob) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                [(target, *row) for row in blobs],
            )
            _ = dst.executemany(
                "INSERT INTO meiva_harness_checkpoint_writes "
                "(thread_id, checkpoint_ns, checkpoint_id, task_id, task_path, idx, channel, type, blob) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [(target, *row) for row in writes],
            )
        tmp_db.chmod(0o600)
        _ = tmp_db.replace(target_db)
        fsync_parent(target_db)
    except BaseException:
        for suffix in ("", "-wal", "-shm"):
            Path(f"{tmp_db}{suffix}").unlink(missing_ok=True)
        raise
    result = ForkThreadResult(
        version=request.version,
        type="thread_forked",
        source_agent=request.source_agent,
        target_agent=request.target_agent,
        target_thread_id=request.target_thread_id,
        checkpoints=len(checkpoints),
    )
    result.check_request(request)
    return result
