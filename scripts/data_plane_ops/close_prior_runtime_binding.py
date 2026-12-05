import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

from psycopg import AsyncConnection
from psycopg.rows import TupleRow

from base.agents.incarnation.write_lease import lock_owner
from base.db.rows import aquery_all
from services.agent_runner.agent_host.scheduling.record_recovery.catalog import (
    log_prior_seal_summary,
    prior_inbound_ids,
    seal_open_prior_bindings,
)


@dataclass(frozen=True)
class AffectedBinding:
    binding_id: str
    epoch: int
    state: str
    revision: int
    current_epoch: int
    machine: str
    source_kind: str | None
    complete_position: int | None
    handoff_end: int | None
    range_end: int | None


async def selection(conn: AsyncConnection[TupleRow], agent: int) -> list[dict[str, object]]:
    return [
        asdict(row)
        for row in await aquery_all(
            conn,
            AffectedBinding,
            """
        SELECT b.binding_id::text, b.epoch, b.state, b.revision, e.seq AS current_epoch, b.machine,
               w.source_kind, w.complete_position, w.handoff_end, w.range_end
        FROM runtime_record_bindings b
        JOIN agents_meta a ON a.id=b.agent_id AND a.machine=b.machine
        JOIN agent_runtime_streams s ON s.agent_id=b.agent_id AND s.active
        JOIN agent_harness_epochs e ON e.agent_id=b.agent_id AND e.seq=s.epoch
           AND e.ended_at IS NULL
        LEFT JOIN runtime_source_watermarks w USING (binding_id)
        WHERE b.agent_id=%s AND a.status='idling' AND b.epoch<e.seq
          AND b.state IN ('active','launch_pending')
        ORDER BY b.binding_id, w.source_kind
        """,
            (agent,),
        )
    ]


async def run(dsn: str, agent: int, reviewed: object | None) -> None:
    owner = None
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn, conn.transaction():
        if reviewed is None:
            _ = await conn.execute("SET TRANSACTION READ ONLY")
        else:
            _ = await conn.execute("SET LOCAL lock_timeout = '500ms'")
            owner = await lock_owner(conn, agent)
            if owner is None or owner.status != "idling":
                raise SystemExit("The agent must still be idling")
        rows = await selection(conn, agent)
        epoch = rows[0]["current_epoch"] if rows else None
        machine = rows[0]["machine"] if rows else None
        inbound_ids = (
            await prior_inbound_ids(conn, agent, machine, epoch)
            if isinstance(machine, str) and isinstance(epoch, int)
            else ()
        )
        plan = {"agent": agent, "bindings": rows, "inbound_ids": list(inbound_ids)}
        if reviewed is None:
            print(json.dumps(plan, indent=2))
            return
        if owner is None or reviewed != plan or not isinstance(epoch, int):
            raise SystemExit("The reviewed selection changed")
        summary = await seal_open_prior_bindings(
            conn, agent, owner.machine, epoch, reviewed_ids=inbound_ids
        )
    await asyncio.to_thread(log_prior_seal_summary, agent, epoch, summary)
    print(json.dumps(asdict(summary), default=str, indent=2))


class _Args(argparse.Namespace):
    agent: int
    apply: Path | None


def main(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(
        description="Close reviewed prior bindings for one idle agent."
    )
    _ = parser.add_argument("--agent", type=int, required=True)
    _ = parser.add_argument("--apply", type=Path, help="Apply the saved read-only preview.")
    args = parser.parse_args(argv, namespace=_Args())
    reviewed = json.loads(args.apply.read_text(encoding="utf-8")) if args.apply else None
    dsn = environ.get("MEIVA_DB_URL")
    if not dsn:
        parser.error("Set MEIVA_DB_URL to the data-plane DSN.")
    asyncio.run(run(dsn, args.agent, reviewed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
