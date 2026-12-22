"""`meiva bridge install|wait`: this machine's Bridge and a claimed session's Inbox."""

from __future__ import annotations

import asyncio
from pathlib import Path
from subprocess import TimeoutExpired
from uuid import UUID

import httpx

from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.external_bridge.cli import make_token_provider
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeHost
from meiva_meta_harness.external_bridge.core.inbox_wait import NotClaimedError, wait_for_inbox
from meiva_meta_harness.external_bridge.launch_agent import (
    BRIDGE_LABEL,
    BridgeLaunch,
    render_bridge_plist,
)
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from meiva_meta_harness.host.system.process_supervisor import ServiceRef, UnitSpec
from meiva_meta_harness.host_deploy import select_deployment
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.install import check_aqua_gui_session

from .root import deploy_runner


def _config(runtime: CommandRuntime) -> RootConfig:
    return load_root_config(runtime.host_home, user_home=runtime.session.user_home)


def _bridge_url(config: RootConfig) -> str:
    return f"http://127.0.0.1:{config.deploy.browser_port}/bridge/v1"


def _install(runtime: CommandRuntime) -> Path:
    platform = runtime.host.platform
    if platform.system != "darwin":
        raise RuntimeError("the Bridge LaunchAgent is for macOS")
    run = deploy_runner(runtime)
    check_aqua_gui_session(
        platform=platform.system,
        environ=runtime.host.environ,
        run_subprocess=run,
        command="meiva bridge install",
    )
    config = _config(runtime)
    token_file = local_mcp_token_file(config.host_home)
    if not token_file.is_file():
        raise FileNotFoundError(f"{token_file} is missing; the Host writes it when it starts")
    state_dir = config.meiva_home / "bridge" / "state"
    (state_dir / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    plist = config.agents_dir / f"{BRIDGE_LABEL}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    content = render_bridge_plist(
        BridgeLaunch(_bridge_url(config), token_file, state_dir),
        python_bin=Path(platform.executable),
        user_home=config.user_home,
        environ=runtime.host.environ,
    )
    unit = UnitSpec(ServiceRef(BRIDGE_LABEL, runtime.host.uid), plist, content, mode=0o600)
    select_deployment(
        platform=platform.system,
        run_subprocess=run,
        sleep=runtime.timers.sleep,
        monotonic=runtime.timers.monotonic,
    ).install(unit, start=True)
    return plist


def cmd_bridge_install(runtime: CommandRuntime) -> int:
    try:
        plist = _install(runtime)
    except (OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva bridge install: {exc}", file=runtime.terminal.stderr)
        return 1
    print(f"installed {plist}", file=runtime.terminal.stdout)
    return 0


async def _wait(config: RootConfig, agent: UUID) -> int:
    async with httpx.AsyncClient(trust_env=False) as http:
        token = make_token_provider(local_mcp_token_file(config.host_home))
        return await wait_for_inbox(BridgeHost(_bridge_url(config), token, http), agent)


def cmd_bridge_wait(runtime: CommandRuntime, agent: UUID) -> int:
    try:
        unread = asyncio.run(_wait(_config(runtime), agent))
    except (NotClaimedError, OSError, ValueError, httpx.HTTPStatusError) as exc:
        print(f"meiva bridge wait: {exc}", file=runtime.terminal.stderr)
        return 1
    print(
        f"{unread} unread Meiva message(s): read them with get_inbox, acknowledge each with "
        "ack_inbox once handled, then start this wait again.",
        file=runtime.terminal.stdout,
    )
    return 0


__all__ = ["cmd_bridge_install", "cmd_bridge_wait"]
