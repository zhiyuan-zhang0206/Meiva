# meiva:link agent/preparation/external/README.md

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg

from agent.preparation.external import LegacyPreparationSeed, import_legacy_preparation
from base.agents.incarnation.write_lease import lock_owner
from base.lm.harness.registry import FileSessionRegistry
from base.paths import external_preparation_journal_dir, harness_sessions_dir


async def import_frozen_seed(dsn: str, home: Path, seed: LegacyPreparationSeed) -> bool:
    async with await psycopg.AsyncConnection.connect(dsn) as conn, conn.transaction():
        owner = await lock_owner(conn, seed.agent_id)
        if owner is None or owner.status != "terminated" or owner.lease_id is not None:
            raise ValueError("the External agent must be frozen before importing preparation")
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
            if registry.load(seed.agent_id, harness=owner.harness) is not None:
                raise ValueError(
                    "the agent has a provider record without a verified preparation seed"
                )
        return await import_legacy_preparation(
            conn, seed, journal_root=external_preparation_journal_dir(home=home)
        )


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
