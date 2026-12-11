# meiva:link agent/preparation/external/README.md

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from pathlib import Path

import psycopg

from agent.preparation.external import LegacyPreparationSeed, install_frozen_seed
from agent.runtime.native.legacy_checkpoint import read_frozen_seed
from base.cluster.machine.configured import ConfiguredMachineIdentity
from base.config import ConfigBoot
from base.daemon.endpoints import ServiceEndpoints
from base.daemon.health import probe_daemon_identity
from base.paths import run_dir
from base.paths.home import resolve_meiva_home


def require_local_repair_runner(home: Path, machine: str) -> Path:
    installed_home = resolve_meiva_home()
    if home.resolve() != installed_home.resolve():
        raise ValueError("repair home must match the current runner's configured Meiva home")
    config = ConfigBoot()
    identity = ConfiguredMachineIdentity(config)
    if identity.name() != machine or "agent-runner" not in identity.role():
        raise ValueError("repair must run on the named current agent runner")
    endpoint = ServiceEndpoints.from_boot(config, runtime=run_dir(installed_home)).of("agent_host")
    health = probe_daemon_identity(
        endpoint.name,
        endpoint.healthz_url(),
        pidfile=endpoint.pidfile,
        expected_home=installed_home,
    )
    if not health.alive:
        raise ValueError(f"could not verify the local agent host for repair: {health.detail}")
    return installed_home


async def _export(dsn: str, home: Path, agent_id: int, *, repair_halted_on: str | None) -> None:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        frozen = await read_frozen_seed(conn, home, agent_id, repair_halted_on=repair_halted_on)
        if frozen is None:
            raise RuntimeError("expected a frozen seed for explicit export")
    print(frozen.seed.model_dump_json())


async def import_frozen_seed(
    dsn: str, home: Path, seed: LegacyPreparationSeed, *, repair_halted_on: str | None = None
) -> bool:
    async with await psycopg.AsyncConnection.connect(dsn) as conn:
        frozen = await read_frozen_seed(
            conn, home, seed.agent_id, repair_halted_on=repair_halted_on
        )
        if frozen is None or frozen.seed != seed:
            raise ValueError("the seed contents disagree with the current frozen preparation")
        return await install_frozen_seed(conn, frozen)


class Arguments(argparse.Namespace):
    seed: Path | None
    export_agent: int | None
    home: Path
    repair_halted_on: str | None


def main(argv: Sequence[str], *, dsn: str | None) -> int:
    parser = argparse.ArgumentParser(
        description="Install preparation from a frozen External checkpoint"
    )
    mode = parser.add_mutually_exclusive_group(required=True)
    _ = mode.add_argument("seed", type=Path, nargs="?")
    _ = mode.add_argument("--export-agent", type=int, help="write a verified seed to stdout")
    _ = parser.add_argument("--home", required=True, type=Path)
    _ = parser.add_argument(
        "--repair-halted-on", metavar="MACHINE", help="repair a preparation halt on its runner"
    )
    args = Arguments()
    _ = parser.parse_args(argv, namespace=args)
    if not dsn:
        parser.error("MEIVA_DB_URL must name the explicitly selected database")
    home = args.home
    if args.repair_halted_on is not None:
        home = require_local_repair_runner(home, args.repair_halted_on)
    if args.export_agent is not None:
        asyncio.run(_export(dsn, home, args.export_agent, repair_halted_on=args.repair_halted_on))
        return 0
    if args.seed is None:
        parser.error("a seed file is required for import")
    seed = LegacyPreparationSeed.model_validate_json(args.seed.read_bytes())
    changed = asyncio.run(
        import_frozen_seed(dsn, home, seed, repair_halted_on=args.repair_halted_on)
    )
    print(
        f"agent {seed.agent_id} epoch {seed.epoch}: {'imported' if changed else 'already imported'}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dsn=os.environ.get("MEIVA_DB_URL")))
