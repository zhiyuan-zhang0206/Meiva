# meiva:link agent/preparation/external/README.md

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path

import psycopg
from langchain_core.messages import AIMessage
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from pydantic import BaseModel

from agent.preparation.external import (
    LegacyPreparationSeed,
    import_legacy_preparation,
    sample_preparation_journal,
)
from base.agents.history.checkpoint_serde import STATIC_CHECKPOINT_MSGPACK_TYPES
from base.agents.history.checkpoint_serializer import CheckpointSerializer
from base.agents.history.delta_read_compat import areconstruct_delta_messages, as_messages
from base.agents.incarnation.write_lease import lock_owner
from base.agents.messages.reply_intent import normalize_last_message_text
from base.agents.messages.token_estimate import ai_message_texts
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_mapping
from base.lm.harness.registry import FileSessionRegistry
from base.paths import external_preparation_journal_dir, harness_sessions_dir


def _channel(value: object) -> Mapping[str, object]:
    if isinstance(value, BaseModel):
        return object_mapping(value.model_dump())
    if is_object_dict(value):
        return value
    if value is None:
        return {}
    raise ValueError("historical preparation channel is unreadable")


def _normalize(
    seed: LegacyPreparationSeed,
    channels: Mapping[str, object],
    *,
    recorded_reply: bool,
) -> LegacyPreparationSeed:
    if channels.get("harness_inputs"):
        raise ValueError("the frozen checkpoint still has unresolved synthetic provider inputs")
    panel = {
        name.removeprefix("meiva_to_user__"): value
        for name, value in channels.items()
        if name
        in (
            "meiva_to_user__panel_written",
            "meiva_to_user__last_seen_compact",
            "meiva_to_user__reminded",
        )
    }
    skill = _channel(channels.get("skill_recall"))
    return LegacyPreparationSeed.model_validate(
        {
            "agent_id": seed.agent_id,
            "epoch": seed.epoch,
            "checkpoint_id": seed.checkpoint_id,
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


async def _verify_seed(
    dsn: str, conn: psycopg.AsyncConnection, seed: LegacyPreparationSeed
) -> None:
    serde = CheckpointSerializer(allowed_msgpack_modules=STATIC_CHECKPOINT_MSGPACK_TYPES)
    async with AsyncPostgresSaver.from_conn_string(dsn, serde=serde) as saver:
        saved = await saver.aget_tuple(
            {"configurable": {"thread_id": str(seed.agent_id), "checkpoint_id": seed.checkpoint_id}}
        )
        if saved is None:
            raise ValueError("the frozen checkpoint is unreadable")
        _ = await areconstruct_delta_messages(saver, saved)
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
        if epoch is None or datetime.fromisoformat(saved.checkpoint["ts"]) < epoch[0]:
            raise ValueError("the frozen checkpoint predates the current preparation epoch")
    expected = _normalize(
        seed, object_mapping(saved.checkpoint["channel_values"]), recorded_reply=recorded_reply
    )
    if expected != seed:
        raise ValueError("the seed contents disagree with the current frozen preparation")


async def import_frozen_seed(dsn: str, home: Path, seed: LegacyPreparationSeed) -> bool:
    journal = await sample_preparation_journal(
        external_preparation_journal_dir(home=home), seed.agent_id, seed.epoch
    )
    async with await psycopg.AsyncConnection.connect(dsn) as conn, conn.transaction():
        owner = await lock_owner(conn, seed.agent_id)
        if owner is None or owner.status == "running" or owner.lease_id is not None:
            raise ValueError(
                "the External agent must be idle with no active writer before importing preparation"
            )
        cursor = await conn.execute(
            "SELECT checkpoint_id FROM checkpoints WHERE thread_id=%s AND checkpoint_ns='' "
            "ORDER BY checkpoint_id DESC LIMIT 1",
            (str(seed.agent_id),),
        )
        row = await cursor.fetchone()
        if (row[0] if row is not None else None) != seed.checkpoint_id:
            raise ValueError("the seed does not name the current frozen checkpoint")
        if seed.checkpoint_id is None:
            registry = FileSessionRegistry(harness_sessions_dir(home=home))
            cursor = await conn.execute(
                "SELECT session_id FROM agent_harness_epochs "
                "WHERE agent_id=%s AND ended_at IS NULL",
                (seed.agent_id,),
            )
            current = await cursor.fetchone()
            if (current is not None and current[0] is not None) or registry.load(
                seed.agent_id, harness=owner.harness
            ) is not None:
                raise ValueError(
                    "the agent has a provider record without a verified preparation seed"
                )
        else:
            await _verify_seed(dsn, conn, seed)
        return await import_legacy_preparation(conn, seed, journal=journal)


class Arguments(argparse.Namespace):
    seed: Path
    home: Path


def main(argv: Sequence[str], *, dsn: str | None) -> int:
    parser = argparse.ArgumentParser(
        description="Install preparation from a frozen External checkpoint"
    )
    _ = parser.add_argument("seed", type=Path)
    _ = parser.add_argument("--home", required=True, type=Path)
    args = Arguments()
    _ = parser.parse_args(argv, namespace=args)
    if not dsn:
        parser.error("MEIVA_DB_URL must name the explicitly selected database")
    seed = LegacyPreparationSeed.model_validate_json(args.seed.read_bytes())
    changed = asyncio.run(import_frozen_seed(dsn, args.home, seed))
    print(
        f"agent {seed.agent_id} epoch {seed.epoch}: {'imported' if changed else 'already imported'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dsn=os.environ.get("MEIVA_DB_URL")))
