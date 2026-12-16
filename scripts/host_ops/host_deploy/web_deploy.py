from __future__ import annotations

import argparse
import json
import os
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path

from services.agent_runner.host_deploy import (
    DEFAULT_WEB_LABEL,
    Clock,
    CoreWebDeployer,
    DetachedSpawner,
    Monotonic,
    Sleep,
    SubprocessRunner,
    UrlProbe,
    default_probe_url,
    default_run_subprocess,
    default_spawn_detached,
    web_plist_label,
)
from services.agent_runner.host_deploy import (
    resolve_web_source as resolve_web_source,
)
from services.agent_runner.host_deploy import (
    validate_web_release as validate_web_release,
)


@dataclass(slots=True)
class WebDeployer(CoreWebDeployer):
    uid: int = os.geteuid()  # type: ignore[assignment]
    clock: Clock = lambda: datetime.now(UTC)
    monotonic: Monotonic = time.monotonic
    sleep: Sleep = time.sleep
    run_subprocess: SubprocessRunner = default_run_subprocess
    probe_url: UrlProbe = default_probe_url
    spawn_detached: DetachedSpawner = default_spawn_detached
    graceful_timeout_s: float = 30.0
    python_executable: Path | None = Path(sys.executable)


def build_default_web_deployer(
    *,
    home: Path,
    user_home: Path,
    uid: int,
    port: int = 8290,
    gateway_port: int = 8280,
    bind_host: str = "127.0.0.1",
    label: str | None = None,
    node_name: str | None = None,
) -> WebDeployer:
    resolved_label = (
        label
        if label is not None
        else (web_plist_label(node_name) if node_name is not None else DEFAULT_WEB_LABEL)
    )
    return WebDeployer(
        home=home.resolve(),
        user_home=user_home.resolve(),
        port=port,
        gateway_port=gateway_port,
        bind_host=bind_host,
        label=resolved_label,
        uid=uid,
    )


class _WebArgs(argparse.Namespace):
    command: str
    home: Path
    user_home: Path | None
    port: int
    gateway_port: int
    label: str | None
    release: str | None
    health_timeout_s: float
    detached: bool


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(description="Safe self-updating deploy/rollback tool for web.")
    subparsers = parser.add_subparsers(dest="command", required=True)
    activate = subparsers.add_parser("activate")
    _ = activate.add_argument("--home", type=Path, default=Path.home() / ".meiva" / "host")
    _ = activate.add_argument("--user-home", type=Path, default=None)
    _ = activate.add_argument("--port", type=int, default=8290)
    _ = activate.add_argument("--gateway-port", type=int, default=8280)
    _ = activate.add_argument("--label", default=None)
    _ = activate.add_argument("--release", required=True)
    _ = activate.add_argument("--health-timeout-s", type=float, default=30.0)
    _ = activate.add_argument("--detached", action="store_true")

    args = _WebArgs()
    _ = parser.parse_args(list(argv), namespace=args)
    if args.release is None:
        raise ValueError("--release is required")
    deployer = build_default_web_deployer(
        home=args.home,
        user_home=(Path.home() if args.user_home is None else args.user_home),
        uid=os.geteuid(),
        port=args.port,
        gateway_port=args.gateway_port,
        label=args.label,
    )
    res = deployer.activate(
        args.release,
        health_timeout_s=args.health_timeout_s,
        detached=args.detached,
    )
    _ = sys.stdout.write(json.dumps(asdict(res), indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
