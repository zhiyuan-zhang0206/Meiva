from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from psycopg import AsyncConnection
from psycopg.errors import LockNotAvailable
from pydantic import BaseModel, ConfigDict

from base.agents.incarnation.write_lease import lock_owner
from base.agents.runtime_events.boundaries import DanglingTurn, dangling_turns
from base.agents.runtime_events.model import SealBatch
from base.agents.runtime_events.store import append_runtime_batch_locked


class CleanupPlan(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    turns: tuple[DanglingTurn, ...]


async def preview(dsn: str) -> CleanupPlan:
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn, conn.transaction():
        _ = await conn.execute("SET TRANSACTION READ ONLY")
        return CleanupPlan(turns=tuple(await dangling_turns(conn)))


async def apply_turn(conn: AsyncConnection, expected: DanglingTurn) -> str:
    try:
        async with conn.transaction():
            _ = await conn.execute("SET LOCAL lock_timeout = '500ms'")
            owner = await lock_owner(conn, expected.agent_id)
            if owner is None or owner.status == "running":
                return "skipped: agent is gone or running"
            current = await dangling_turns(conn, agent_id=expected.agent_id)
            if current != [expected]:
                return "skipped: stream, turn, or timing evidence changed"
            head = await append_runtime_batch_locked(
                conn,
                expected.agent_id,
                SealBatch(
                    epoch=expected.epoch,
                    context_id=expected.context_id,
                    events=(expected.end_event(),),
                ),
            )
            return "closed" if head is not None else "skipped: stream is inactive"
    except LockNotAvailable:
        return "skipped: ownership or stream lock is busy"


async def apply_plan(dsn: str, plan: CleanupPlan) -> None:
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        for turn in plan.turns:
            result = await apply_turn(conn, turn)
            print(
                json.dumps(
                    {"agent_id": turn.agent_id, "turn_id": str(turn.turn_id), "result": result}
                )
            )


class _Args(argparse.Namespace):
    dsn: str | None
    apply: Path | None


def main(argv: Sequence[str], *, environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(
        description="Close idle runtime timeline turns from a reviewed plan."
    )
    _ = parser.add_argument("--dsn", help="PostgreSQL DSN, defaults to MEIVA_DB_URL.")
    mode = parser.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("--dry-run", action="store_true", help="Print the read-only JSON plan.")
    _ = mode.add_argument(
        "--apply", type=Path, metavar="PLAN_JSON", help="Apply the saved preflight plan."
    )
    args = _Args()
    _ = parser.parse_args(argv, namespace=args)
    dsn = args.dsn or environ.get("MEIVA_DB_URL")
    if not dsn:
        parser.error("Pass --dsn or set MEIVA_DB_URL")
    if args.apply is None:
        plan = asyncio.run(preview(dsn))
        print(plan.model_dump_json(indent=2))
    else:
        plan = CleanupPlan.model_validate_json(args.apply.read_text(encoding="utf-8"))
        asyncio.run(apply_plan(dsn, plan))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], environ=dict(os.environ)))
