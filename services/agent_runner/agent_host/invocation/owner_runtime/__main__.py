import argparse
import asyncio
import logging
import os
import random
import secrets
import signal
import sqlite3
import sys
from collections.abc import Mapping
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db.sqlite.write import verify_sqlite_version
from base.host.env.bootstrap import launcher_context
from base.log import guard_default_logging
from base.native_process.loaded_commit import LoadedCommit
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL

from ...lifecycle.instance import HeldInstanceLock, take_instance_lock
from ..provider.owner_turn import OWNER_HARNESS_ENV_KEYS
from .config import NodeConfig, read_config, read_local_token, require_directory
from .process import OwnerProcess, digest_local_token, serve_owner
from .schedules import ScheduleLaunch

_LOCAL_ENV = frozenset({"PATH", "TMPDIR", "LANG", "LC_ALL", "LC_CTYPE"})


class _OwnerArguments(argparse.Namespace):
    home: Path
    config: Path


async def _run(instance: HeldInstanceLock, process: OwnerProcess) -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)
    try:
        await serve_owner(instance, process, stop)
    finally:
        for sig in (signal.SIGINT, signal.SIGTERM):
            _ = loop.remove_signal_handler(sig)


def _runner_provider_environment(
    config: NodeConfig, environ: Mapping[str, str]
) -> Mapping[str, str]:
    if not any(
        entry.activate and entry.native is not None and entry.native.model_credentials_from_runner
        for entry in config.agents
    ):
        return {}
    if launcher_context(environ) != "runner":
        raise ValueError("Native managed model credentials require a runner launcher delivery")
    return environ


def main() -> None:
    guard_default_logging()
    parser = argparse.ArgumentParser(description="Run an owner-local MetaHarness agent host.")
    _ = parser.add_argument("--home", type=Path, required=True, help="Absolute node home")
    _ = parser.add_argument(
        "--config", type=Path, required=True, help="Node JSON config in the node home"
    )
    args = _OwnerArguments()
    _ = parser.parse_args(namespace=args)
    logging.basicConfig(level=logging.INFO)
    home = require_directory(args.home)
    verify_sqlite_version(sqlite3.sqlite_version_info)
    instance = take_instance_lock(home)
    try:
        config = read_config(args.config, home=home)
        token_digest = digest_local_token(read_local_token(config.local_token_file, home=home))
        environment = {
            key: value for key, value in os.environ.items() if key in OWNER_HARNESS_ENV_KEYS
        }
        environment["HOME"] = str(home)
        schedule_environment = {
            key: value for key, value in environment.items() if key in _LOCAL_ENV
        }
        schedule_environment.update(HOME=str(home), MEIVA_HOME=str(home))
        native = {}
        if any(entry.activate and entry.native is not None for entry in config.agents):
            from .native import native_graphs

            native = native_graphs(
                config,
                home=home,
                executable=sys.executable,
                environ=schedule_environment,
                rng=random.SystemRandom(),
                runner_provider_environment=_runner_provider_environment(config, os.environ),
            )
        # meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md
        os.environ.clear()
        os.environ.update(schedule_environment)
        process = OwnerProcess(
            config,
            LoadedCommit.capture(),
            token_digest,
            environment,
            sys.platform == "darwin",
            Clock(ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS),
            ScheduleLaunch(
                Path(sys.executable),
                schedule_environment,
                SYSTEM_PROCESS_CONTROL,
                home,
                os.geteuid(),
            ),
            os.geteuid(),
            os.getpid(),
            native,
            lambda: secrets.token_hex(32),
        )
        asyncio.run(_run(instance, process))
    finally:
        instance.close()


if __name__ == "__main__":
    main()
