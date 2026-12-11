# meiva:link agent/preparation/external/README.md

from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import TypeGuard

import psycopg
from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from psycopg.rows import DictRow, TupleRow, dict_row
from pydantic import BaseModel, TypeAdapter, ValidationError

from agent.preparation.external import (
    FrozenPreparation,
    LegacyPreparationSeed,
    sample_frozen_preparation,
)
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import areconstruct_delta_messages, as_messages
from base.agents.messages.reply_intent import normalize_last_message_text
from base.agents.messages.token_estimate import ai_message_texts
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping

_PANEL_CHANNELS = frozenset(
    ("meiva_to_user__panel_written", "meiva_to_user__last_seen_compact", "meiva_to_user__reminded")
)
_CODE_BOOKMARK = "meiva_code__last_seen_compact"
_STRING_SETS = frozenset(
    ("meiva_code__injected_hashes", "meiva_code__injected_paths", "meiva_sdk_reminder__reminded")
)
_EMPTY_QUEUES = frozenset(("meiva_memory__personal_notes", "meiva_memory__shared_notes"))
_STRING_SET = TypeAdapter[set[str] | frozenset[str]](set[str] | frozenset[str])


def _channel(value: object) -> Mapping[str, object]:
    if isinstance(value, BaseModel):
        return object_mapping(value.model_dump())
    if is_object_dict(value):
        return value
    if value is None:
        return {}
    raise ValueError("historical preparation channel is unreadable")


def _discarded_checkpoint_channels(
    channels: Mapping[str, object],
) -> dict[str, int | tuple[str, ...]]:
    if channels.get("harness_inputs"):
        raise ValueError("the frozen checkpoint still has unresolved synthetic provider inputs")
    private_channels = (
        name
        for name in channels
        if "__" in name and not name.startswith(("__", "branch:")) and name not in _PANEL_CHANNELS
    )
    return {name: _discarded_value(name, channels[name]) for name in sorted(private_channels)}


def _discarded_value(name: str, value: object) -> int | tuple[str, ...]:
    if name == _CODE_BOOKMARK:
        if type(value) is not int or value < 0:
            raise ValueError(f"invalid checkpoint compaction bookmark: {name}")
        return value
    if name not in _STRING_SETS and name not in _EMPTY_QUEUES:
        raise ValueError(f"plugin-private checkpoint channel needs review: {name}")
    try:
        strings = tuple(sorted(_STRING_SET.validate_python(value, strict=True)))
    except ValidationError as exc:
        raise TypeError(f"expected a string set in checkpoint channel: {name}") from exc
    if name in _EMPTY_QUEUES and strings:
        raise ValueError(f"pending memory checks in checkpoint channel need review: {name}")
    return strings


def _normalize(
    seed: LegacyPreparationSeed,
    channels: Mapping[str, object],
    *,
    recorded_reply: bool,
) -> LegacyPreparationSeed:
    discarded_channels = _discarded_checkpoint_channels(channels)
    panel = {
        name.removeprefix("meiva_to_user__"): value
        for name, value in channels.items()
        if name in _PANEL_CHANNELS
    }
    skill = _channel(channels.get("skill_recall"))
    return LegacyPreparationSeed.model_validate(
        {
            "agent_id": seed.agent_id,
            "epoch": seed.epoch,
            "checkpoint_id": seed.checkpoint_id,
            "discarded_channels": discarded_channels,
            "compact_version": _channel(channels.get("compact")).get("version", 0),
            "memory": _channel(channels["memory"]) if "memory" in channels else None,
            "panel": {"panel_written": False, "last_seen_compact": 0, "reminded": [], **panel}
            if panel
            else None,
            "skills": {
                "window": skill.get("window", 0),
                "read": channels.get("skill_reads", []),
                "prompted": skill.get("prompted", []),
            }
            if skill or "skill_reads" in channels
            else None,
            "has_assistant_reply": recorded_reply
            or any(
                isinstance(msg, AIMessage)
                and normalize_last_message_text(ai_message_texts(msg)["output"])
                for msg in as_messages(channels.get("messages", []))
            ),
        }
    )


def _dict_rows(
    conn: psycopg.AsyncConnection[TupleRow | DictRow],
) -> TypeGuard[psycopg.AsyncConnection[DictRow]]:
    return conn.row_factory is dict_row


async def _saved_checkpoint(
    conn: psycopg.AsyncConnection[TupleRow | DictRow], seed: LegacyPreparationSeed
) -> tuple[Mapping[str, object], datetime]:
    serde = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    prior_factory = conn.row_factory
    conn.row_factory = dict_row
    try:
        checkpoint_conn = conn
        if not _dict_rows(checkpoint_conn):
            raise RuntimeError("checkpoint reader requires dictionary rows")
        saver = AsyncPostgresSaver(checkpoint_conn, serde=serde)
        saved = await saver.aget_tuple(
            {"configurable": {"thread_id": str(seed.agent_id), "checkpoint_id": seed.checkpoint_id}}
        )
        if saved is None:
            raise ValueError("the frozen checkpoint is unreadable")
        _ = await areconstruct_delta_messages(saver, saved)
        return (
            object_mapping(saved.checkpoint["channel_values"]),
            datetime.fromisoformat(saved.checkpoint["ts"]),
        )
    finally:
        conn.row_factory = prior_factory


async def read_legacy_checkpoint(
    conn: psycopg.AsyncConnection, seed: LegacyPreparationSeed
) -> LegacyPreparationSeed:
    channels, checkpoint_at = await _saved_checkpoint(conn, seed)
    cursor = await conn.execute(
        "SELECT m.last_message_text IS NOT NULL AND NOT EXISTS ("
        "    SELECT 1 FROM agent_harness_epochs e WHERE e.agent_id=m.id AND e.harness<>m.harness"
        ") FROM agents_meta m WHERE m.id=%s",
        (seed.agent_id,),
    )
    recorded_reply = await cursor.fetchone() == (True,)
    if seed.epoch > 0:
        cursor = await conn.execute(
            "SELECT started_at FROM agent_harness_epochs WHERE agent_id=%s AND seq=%s",
            (seed.agent_id, seed.epoch),
        )
        epoch = await cursor.fetchone()
        if epoch is None or checkpoint_at < epoch[0]:
            raise ValueError("the frozen checkpoint predates the current preparation epoch")
    return _normalize(seed, channels, recorded_reply=recorded_reply)


async def read_frozen_seed(
    conn: psycopg.AsyncConnection,
    home: Path,
    agent_id: int,
    *,
    transfer_target: str | None = None,
    repair_halted_on: str | None = None,
) -> FrozenPreparation | None:
    return await sample_frozen_preparation(
        conn,
        home,
        agent_id,
        read_checkpoint=read_legacy_checkpoint,
        transfer_target=transfer_target,
        repair_halted_on=repair_halted_on,
    )
