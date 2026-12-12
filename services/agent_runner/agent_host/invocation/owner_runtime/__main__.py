import argparse
import asyncio
import logging
import os
import signal
import sqlite3
import sys
from pathlib import Path

from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db.sqlite.write import verify_sqlite_version
from base.native_process.loaded_commit import LoadedCommit

from ...lifecycle.instance import HeldInstanceLock, take_instance_lock
from .config import read_config, read_local_token, require_directory
from .process import OwnerProcess, digest_local_token, serve_owner

_PROVIDER_ENV = frozenset(
    {
        "PATH",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "NO_PROXY",
        "SSL_CERT_FILE",
        "NODE_EXTRA_CA_CERTS",
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "CLAUDE_CODE_OAUTH_TOKEN",
    }
)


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


def main() -> None:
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
    config = read_config(args.config, home=home)
    token_digest = digest_local_token(read_local_token(config.local_token_file, home=home))
    environment = {key: value for key, value in os.environ.items() if key in _PROVIDER_ENV}
    environment["HOME"] = str(home)
    process = OwnerProcess(
        config,
        LoadedCommit.capture(),
        token_digest,
        environment,
        sys.platform == "darwin",
        Clock(ClockConfig("UTC", None, message_timestamp_weekday=False), timers=SYSTEM_TIMERS),
    )
    instance = take_instance_lock(home)
    try:
        asyncio.run(_run(instance, process))
    finally:
        instance.close()


if __name__ == "__main__":
    main()
