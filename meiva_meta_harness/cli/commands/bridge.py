"""`meiva bridge install|chatgpt|wait`: this machine's Bridge, and what reaches it."""

from __future__ import annotations

import asyncio
from pathlib import Path
from subprocess import TimeoutExpired
from typing import Literal
from uuid import UUID

import httpx

from base.host.atomic_io import write_text_atomic
from meiva_meta_harness.cli.database.runtime import CommandRuntime
from meiva_meta_harness.external_bridge.chatgpt_launch import (
    CHATGPT_LABEL,
    CODEX_PATH_VARIABLE,
    render_chatgpt_plist,
    render_codex_command,
)
from meiva_meta_harness.external_bridge.cli import make_token_provider
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeHost
from meiva_meta_harness.external_bridge.core.codex_socket import chatgpt_sockets_dir
from meiva_meta_harness.external_bridge.core.inbox_wait import NotClaimedError, wait_for_inbox
from meiva_meta_harness.external_bridge.launch_agent import (
    BRIDGE_LABEL,
    BridgeLaunch,
    render_bridge_plist,
)
from meiva_meta_harness.host.host_bootstrap import local_mcp_token_file
from meiva_meta_harness.host.system.process_supervisor import (
    ProcessSupervisor,
    ServiceRef,
    UnitSpec,
)
from meiva_meta_harness.host_deploy import SubprocessRunner, select_deployment
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.install import check_aqua_gui_session

from .root import deploy_runner

_CHATGPT_NEXT = {
    "once": "ChatGPT is open and connected until you quit it.",
    "always": "ChatGPT connects every time it is opened. Quit it and open it again once.",
    "never": "ChatGPT uses its own Codex the next time it is opened.",
}


def _config(runtime: CommandRuntime) -> RootConfig:
    return load_root_config(runtime.host_home, user_home=runtime.session.user_home)


def _bridge_url(config: RootConfig) -> str:
    return f"http://127.0.0.1:{config.deploy.browser_port}/bridge/v1"


def _state_dir(config: RootConfig) -> Path:
    return config.meiva_home / "bridge" / "state"


def _gui_runner(runtime: CommandRuntime, command: str) -> SubprocessRunner:
    platform = runtime.host.platform.system
    if platform != "darwin":
        raise RuntimeError("this command is for macOS")
    run = deploy_runner(runtime)
    check_aqua_gui_session(
        platform=platform,
        environ=runtime.host.environ,
        run_subprocess=run,
        command=command,
    )
    return run


def _supervisor(runtime: CommandRuntime, run: SubprocessRunner) -> ProcessSupervisor:
    return select_deployment(
        platform=runtime.host.platform.system,
        run_subprocess=run,
        sleep=runtime.timers.sleep,
        monotonic=runtime.timers.monotonic,
    )


def _install(runtime: CommandRuntime) -> Path:
    run = _gui_runner(runtime, "meiva bridge install")
    config = _config(runtime)
    token_file = local_mcp_token_file(config.host_home)
    if not token_file.is_file():
        raise FileNotFoundError(f"{token_file} is missing; the Host writes it when it starts")
    state_dir = _state_dir(config)
    (state_dir / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    plist = config.agents_dir / f"{BRIDGE_LABEL}.plist"
    content = render_bridge_plist(
        BridgeLaunch(_bridge_url(config), token_file, state_dir),
        python_bin=Path(runtime.host.platform.executable),
        user_home=config.user_home,
        environ=runtime.host.environ,
    )
    unit = UnitSpec(ServiceRef(BRIDGE_LABEL, runtime.host.uid), plist, content, mode=0o600)
    _supervisor(runtime, run).install(unit, start=True)
    return plist


def cmd_bridge_install(runtime: CommandRuntime) -> int:
    try:
        plist = _install(runtime)
    except (OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva bridge install: {exc}", file=runtime.terminal.stderr)
        return 1
    print(f"installed {plist}", file=runtime.terminal.stdout)
    return 0


def _checked(run: SubprocessRunner, *command: str) -> None:
    code, output = run(command, None)
    if code != 0:
        raise RuntimeError(f"{command[0]} failed (exit={code}): {output.strip()}")


def _write_codex_command(config: RootConfig) -> Path:
    path = config.meiva_home / "bridge" / "bin" / "codex"
    content = render_codex_command(
        # The link that every release moves, so the command never has to be written again.
        venv=config.host_home / "current" / ".venv",
        sockets_dir=chatgpt_sockets_dir(_state_dir(config)),
    )
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    write_text_atomic(path, content, mode=0o700)
    return path


def _connect_chatgpt(runtime: CommandRuntime, connect: Literal["once", "always", "never"]) -> None:
    run = _gui_runner(runtime, f"meiva bridge chatgpt {connect}")
    config = _config(runtime)
    service = ServiceRef(CHATGPT_LABEL, runtime.host.uid)
    plist = config.agents_dir / f"{CHATGPT_LABEL}.plist"
    match connect:
        case "once":
            if run(("pgrep", "-x", "ChatGPT"), None)[0] == 0:
                raise RuntimeError("ChatGPT is open; quit it, then run this again")
            command = _write_codex_command(config)
            _checked(run, "open", "-a", "ChatGPT", "--env", f"{CODEX_PATH_VARIABLE}={command}")
        case "always":
            logs_dir = _state_dir(config) / "logs"
            logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            content = render_chatgpt_plist(command=_write_codex_command(config), logs_dir=logs_dir)
            _supervisor(runtime, run).install(UnitSpec(service, plist, content), start=True)
        case "never":
            _supervisor(runtime, run).remove(service, unit_path=plist)
            _checked(run, "launchctl", "unsetenv", CODEX_PATH_VARIABLE)


def cmd_bridge_chatgpt(runtime: CommandRuntime, connect: Literal["once", "always", "never"]) -> int:
    try:
        _connect_chatgpt(runtime, connect)
    except (OSError, RuntimeError, TimeoutExpired, ValueError) as exc:
        print(f"meiva bridge chatgpt: {exc}", file=runtime.terminal.stderr)
        return 1
    print(_CHATGPT_NEXT[connect], file=runtime.terminal.stdout)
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


__all__ = ["cmd_bridge_chatgpt", "cmd_bridge_install", "cmd_bridge_wait"]
