"""Composition root and CLI entrypoint for the resident `meiva-root` daemon."""

from __future__ import annotations

import argparse
import contextlib
import os
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from base.native_process.loaded_commit import LoadedCommit
from base.native_process.os_platform import Platform
from base.paths.home import user_home as resolve_user_home
from base.paths.host_home import host_home as resolve_host_home
from meiva_meta_harness.host_deploy import (
    default_health_probe,
    default_http_post,
    default_probe_url,
    default_run_subprocess,
    select_deployment,
)

from .app import build_server
from .config import RootHost, load_root_config
from .lifecycle import RootEffects


class _ServerArgs(argparse.Namespace):
    host_home: Path | None
    host: str | None
    port: int | None


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meiva_meta_harness.host_root",
        description="Resident Meiva host supervisor daemon.",
    )
    _ = parser.add_argument("--host-home", type=Path, default=None)
    _ = parser.add_argument("--host", default=None)
    _ = parser.add_argument("--port", type=int, default=None)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    args = _ServerArgs()
    _ = _build_parser().parse_args(raw_argv, namespace=args)
    resolved_user = resolve_user_home().resolve()
    resolved_host = (
        resolve_host_home(os.environ, user_home=resolved_user)
        if args.host_home is None
        else args.host_home
    ).resolve()
    read_config = partial(load_root_config, resolved_host, user_home=resolved_user)
    config = read_config()
    supervisor = select_deployment(
        platform=Platform.current().system,
        run_subprocess=default_run_subprocess,
        sleep=time.sleep,
        monotonic=time.monotonic,
    )
    effects = RootEffects(
        supervisor=supervisor,
        uid=os.geteuid(),
        run_subprocess=default_run_subprocess,
        probe_health=default_health_probe,
        probe_url=default_probe_url,
        http_post=default_http_post,
        clock=lambda: datetime.now(UTC),
        monotonic=time.monotonic,
        sleep=time.sleep,
    )
    server = build_server(
        RootHost.of(config, read_config),
        effects=effects,
        root_pid=os.getpid(),
        root_sha=LoadedCommit.capture().sha,
        bind_host=config.bind_host if args.host is None else args.host,
        port=config.root_port if args.port is None else args.port,
    )
    # uvicorn re-raises SIGINT after its graceful shutdown.
    with contextlib.suppress(KeyboardInterrupt):
        server.run()
    return 0 if server.started else 1


__all__ = ["main"]
