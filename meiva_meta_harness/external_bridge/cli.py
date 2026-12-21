from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.env.process_lifecycle import SERVICE_UNIT_LIFECYCLE
from base.host.env.processes import BASE_OS_KEYS
from base.host.system.launchd import render_unit_plist, write_launchd_plist
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    HttpAgyConversationPort,
    antigravity_rpc,
    discover_antigravity_server,
    wait_for_antigravity_server,
)
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths
from meiva_meta_harness.external_bridge.codex_cli import CodexEndpoint, run_codex
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender, sender_lock
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient
from meiva_meta_harness.external_bridge.core.codex_socket import discover_codex_daemon_socket
from meiva_meta_harness.external_bridge.core.state import open_state

_log = logging.getLogger(__name__)
_LABEL_SUFFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
_BRIDGE_LAUNCHD_LIFECYCLE: Mapping[str, object] = {
    "LimitLoadToSessionType": "Aqua",
    **SERVICE_UNIT_LIFECYCLE,
}


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path
    python_executable: Path
    darwin: bool
    uid: int
    clock: Callable[[], float] | None = None


class _BridgeArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bridge_url: str
    token_file: Path
    agent_uuid: str
    binding_id: str
    generation: int
    pairing_file: Path
    state_dir: Path


class _ParsedBridgeArgs(_BridgeArgs):
    session_id: str
    transcript_path: Path | None = None
    ls_address: str | None = None
    csrf_token: str | None = None
    install_launchd: str | None = None


class _DesktopArgs(_BridgeArgs):
    thread_id: str
    daemon_socket: Path | None = None
    install_launchd: str | None = None


def build_parser(*, desktop: bool = False) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meiva_meta_harness.external_bridge" + (" codex-desktop" if desktop else ""),
        description="Connect one selected external session to its Meiva Host.",
        epilog=None if desktop else "Use codex-desktop --help for the Codex Desktop mode.",
    )
    _ = parser.add_argument(
        "--bridge-url", required=True, help="Meiva Host /bridge/v1 endpoint URL."
    )
    _ = parser.add_argument(
        "--token-file", type=Path, required=True, help="File containing the isolated daemon bearer."
    )
    _ = parser.add_argument("--agent-uuid", required=True)
    _ = parser.add_argument("--state-dir", type=Path, required=True, help="Bridge state directory.")
    _ = parser.add_argument("--binding-id", required=True, help="Current claimed binding ID.")
    _ = parser.add_argument("--generation", type=int, required=True)
    _ = parser.add_argument("--pairing-file", type=Path, required=True)
    if desktop:
        _ = parser.add_argument(
            "--thread-id", required=True, help="Explicitly claimed Codex thread."
        )
        _ = parser.add_argument(
            "--daemon-socket",
            type=Path,
            help="Override automatic Codex daemon control socket discovery (absolute path).",
        )
        _ = parser.add_argument(
            "--install-launchd",
            metavar="SUFFIX",
            help="Write the local Codex LaunchAgent with this label suffix, without starting it.",
        )
        return parser
    _ = parser.add_argument("--session-id", required=True, help="Local Cascade identifier.")
    _ = parser.add_argument("--transcript-path", type=Path, help="Override transcript file path.")
    _ = parser.add_argument(
        "--ls-address", help="Override automatic endpoint discovery (host:port)."
    )
    _ = parser.add_argument("--csrf-token", help="Provider local RPC CSRF token.")
    _ = parser.add_argument(
        "--install-launchd",
        metavar="SUFFIX",
        help="Write the local Antigravity LaunchAgent with this label suffix, without starting it.",
    )
    return parser


def _resolve_transcript_path(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> Path:
    if args.transcript_path is not None:
        return args.transcript_path

    return transcript_paths(args.session_id, home=ctx.home_dir)[0]


def make_token_provider(token_file: Path) -> Callable[[], str]:
    def read() -> str:
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError("Daemon bearer file is empty")
        return token

    _ = read()
    return read


def _discover_cascade(cascade: str, home: Path) -> AntigravityServer:
    def probe(server: AntigravityServer, timeout: float) -> bool:
        try:
            result = antigravity_rpc(
                "GetConversationMetadata",
                {"conversationId": cascade},
                server=server,
                timeout=timeout,
            )
        except (OSError, RuntimeError, ValueError):
            return False
        trajectory = result.get("trajectoryId")
        return isinstance(trajectory, str) and bool(trajectory)

    return discover_antigravity_server(home_dir=home, timeout=8, probe=probe)


async def _app_server(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> AntigravityServer:
    if args.ls_address is None:
        return await asyncio.to_thread(_discover_cascade, args.session_id, ctx.home_dir)
    port = HttpAgyConversationPort.from_endpoint(
        ls_address=args.ls_address, csrf_token=args.csrf_token, environ=ctx.environ
    )
    server = port.server
    if server is None or not server.csrf_token:
        raise ValueError("The attached sender requires an authenticated app endpoint")
    return server


def _binding(args: _BridgeArgs, provider: Harness, session: str) -> BridgeBinding:
    return BridgeBinding(
        agent_uuid=UUID(args.agent_uuid),
        binding_id=args.binding_id,
        generation=args.generation,
        provider=provider.value,
        native_session_id=session,
    )


def _pairing(path: Path) -> str:
    pairing = path.read_text(encoding="utf-8").strip()
    if not pairing:
        raise ValueError("Pairing capability file is empty")
    return pairing


async def _run_desktop(args: _DesktopArgs, ctx: BridgeCliContext) -> None:
    binding = _binding(args, Harness.CODEX, args.thread_id)
    discover = partial(discover_codex_daemon_socket, home_dir=ctx.home_dir, environ=ctx.environ)
    endpoint = CodexEndpoint(
        args.daemon_socket,
        ctx.uid,
        ctx.darwin,
        discover=discover if args.daemon_socket is None else None,
        clock=ctx.clock,
    )
    async with httpx.AsyncClient(trust_env=False) as http:
        bridge = BridgeClient(
            args.bridge_url,
            binding,
            make_token_provider(args.token_file),
            _pairing(args.pairing_file),
            http,
        )
        await run_codex(bridge, endpoint, args.state_dir)


async def _run_attached(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    binding = _binding(args, Harness.ANTIGRAVITY, args.session_id)
    record = _resolve_transcript_path(args, ctx).resolve(strict=True)
    if record.name != "transcript_full.jsonl" or record.parents[2].name != args.session_id:
        raise ValueError("The full record must belong to the selected Cascade")
    pairing = _pairing(args.pairing_file)
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = args.state_dir / f"{binding.binding_id}.{binding.generation}.db"
    if ctx.clock is None:
        raise ValueError("The attached sender requires an injected wall clock")
    clock = ctx.clock
    with sender_lock(record.with_name(".meiva-attached-sender.lock")):
        state = open_state(state_path, binding, darwin=ctx.darwin)
        async with httpx.AsyncClient(trust_env=False) as http:
            bridge = BridgeClient(
                args.bridge_url, binding, make_token_provider(args.token_file), pairing, http
            )

            async def connect() -> AntigravityServer:
                return await _app_server(args, ctx)

            server = await wait_for_antigravity_server(connect)
            session = AntigravitySession(
                args.session_id,
                http,
                connect,
                server=server,
                record_root=record.parents[3],
                clock=clock,
            )
            await AttachedSender(
                bridge,
                state,
                AntigravityRecord(record, session_id=args.session_id, clock=clock),
                session.send,
                session.observe,
                active_subagents=lambda: session.last_subagents,
                live_planner_step=lambda: session.last_planner_step_index,
                clock=clock,
                send_media=session.send,
            ).run()


def _write_bridge_launchd(
    *,
    label: str,
    program: list[str],
    state: Path,
    ctx: BridgeCliContext,
    extra_env: Mapping[str, str] | None = None,
) -> Path:
    logs = state / "logs"
    plist = ctx.home_dir / "Library" / "LaunchAgents" / f"{label}.plist"
    environment = {key: value for key, value in ctx.environ.items() if key in BASE_OS_KEYS}
    environment["HOME"] = str(ctx.home_dir.resolve())
    for key, value in (extra_env or {}).items():
        environment[key] = value
    rendered = render_unit_plist(
        label=label,
        program_arguments=program,
        working_directory=state,
        stdout_path=logs / f"{label}.stdout.log",
        stderr_path=logs / f"{label}.stderr.log",
        environment=environment,
        lifecycle=_BRIDGE_LAUNCHD_LIFECYCLE,
    )
    logs.mkdir(parents=True, exist_ok=True)
    write_launchd_plist(plist, rendered)
    return plist


def _base_program(
    args: _BridgeArgs, binding: BridgeBinding, ctx: BridgeCliContext, *, subcommand: str | None
) -> list[str]:
    program = [
        str(ctx.python_executable.parent.resolve() / ctx.python_executable.name),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.external_bridge",
    ]
    if subcommand is not None:
        program.append(subcommand)
    program.extend(
        (
            "--bridge-url",
            args.bridge_url,
            "--token-file",
            str(args.token_file.resolve()),
            "--agent-uuid",
            str(binding.agent_uuid),
            "--binding-id",
            binding.binding_id,
            "--generation",
            str(binding.generation),
            "--pairing-file",
            str(args.pairing_file.resolve()),
        )
    )
    return program


def _validate_launchd_suffix(suffix: str) -> None:
    if _LABEL_SUFFIX.fullmatch(suffix) is None or ".." in suffix:
        raise ValueError(f"Invalid bridge label suffix: {suffix!r}")


def _install_launchd(args: _ParsedBridgeArgs, ctx: BridgeCliContext, suffix: str) -> Path:
    binding = _binding(args, Harness.ANTIGRAVITY, args.session_id)
    if args.ls_address is not None or args.csrf_token is not None:
        raise ValueError("The installed LaunchAgent uses automatic endpoint discovery")
    _validate_launchd_suffix(suffix)
    state = args.state_dir.resolve()
    program = _base_program(args, binding, ctx, subcommand=None)
    program.extend(("--session-id", args.session_id, "--state-dir", str(state)))
    if args.transcript_path is not None:
        program.extend(("--transcript-path", str(args.transcript_path.resolve())))
    return _write_bridge_launchd(
        label=f"meiva.bridge.antigravity.{suffix}",
        program=program,
        state=state,
        ctx=ctx,
        extra_env={},
    )


def _install_codex_launchd(args: _DesktopArgs, ctx: BridgeCliContext, suffix: str) -> Path:
    binding = _binding(args, Harness.CODEX, args.thread_id)
    if args.daemon_socket is not None and not args.daemon_socket.is_absolute():
        raise ValueError("The Codex daemon socket path must be absolute")
    _validate_launchd_suffix(suffix)
    state = args.state_dir.resolve()
    program = _base_program(args, binding, ctx, subcommand="codex-desktop")
    program.extend(("--thread-id", args.thread_id, "--state-dir", str(state)))
    if args.daemon_socket is not None:
        program.extend(("--daemon-socket", str(args.daemon_socket.resolve())))
    extra_env: dict[str, str] = {}
    raw_codex_home = ctx.environ.get("CODEX_HOME", "").strip()
    if raw_codex_home:
        extra_env["CODEX_HOME"] = raw_codex_home
    return _write_bridge_launchd(
        label=f"meiva.bridge.codex.{suffix}",
        program=program,
        state=state,
        ctx=ctx,
        extra_env=extra_env,
    )


def run_cli(argv: Sequence[str], *, ctx: BridgeCliContext) -> int:
    if argv and argv[0] == "codex-desktop":
        desktop = build_parser(desktop=True).parse_args(list(argv[1:]))
        desktop_args = _DesktopArgs.model_validate(vars(desktop))
        if desktop_args.install_launchd is not None:
            _log.info(
                "Installed bridge LaunchAgent %s",
                _install_codex_launchd(desktop_args, ctx, desktop_args.install_launchd),
            )
        else:
            asyncio.run(_run_desktop(desktop_args, ctx))
        return 0
    ns = build_parser().parse_args(list(argv))
    args = _ParsedBridgeArgs.model_validate(vars(ns))
    if args.install_launchd is not None:
        _log.info(
            "Installed bridge LaunchAgent %s", _install_launchd(args, ctx, args.install_launchd)
        )
    else:
        asyncio.run(_run_attached(args, ctx))
    return 0
