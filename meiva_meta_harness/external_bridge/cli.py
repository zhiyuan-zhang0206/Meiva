from __future__ import annotations

import argparse
import asyncio
import logging
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import BaseModel, ConfigDict

from base.host.env.process_lifecycle import ProcessKind, unit_lifecycle
from base.host.env.processes import ProcessHomes, process_environment
from base.paths.home import home_from_env
from base.paths.host_home import host_home
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.mcp_client import McpStreamableClient
from meiva_meta_harness.harness.antigravity.rpc import (
    AntigravityServer,
    HttpAgyConversationPort,
    antigravity_rpc,
    discover_antigravity_server,
    wait_for_antigravity_server,
)
from meiva_meta_harness.harness.antigravity.transcript.snapshot import transcript_paths
from meiva_meta_harness.host.system.cron.mechanics import write_launchd_plist
from meiva_meta_harness.host_deploy.contracts import validate_node_name
from meiva_meta_harness.host_deploy.plist import BRIDGE_PLIST_PREFIX, render_unit_plist

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path
    python_executable: Path


class _ParsedBridgeArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    mcp_url: str
    token_file: Path | None = None
    token: str | None = None
    agent_uuid: str
    ls_address: str | None = None
    binding_id: str
    pairing_file: Path
    session_id: str
    transcript_path: Path | None = None
    state_dir: Path
    csrf_token: str | None = None
    install_launchd: str | None = None
    host_home: Path | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meiva_meta_harness.external_bridge",
        description="Standalone client bridge connecting an external coding runtime to Meiva MCP.",
    )
    _ = parser.add_argument(
        "--mcp-url", required=True, help="Meiva External MCP /mcp endpoint URL."
    )
    _ = parser.add_argument(
        "--token-file", type=Path, help="File containing the Meiva bearer token."
    )
    _ = parser.add_argument("--token", help="Literal Meiva bearer token (prefer --token-file).")
    _ = parser.add_argument("--agent-uuid", required=True)
    _ = parser.add_argument(
        "--session-id",
        "--conversation-id",
        dest="session_id",
        required=True,
        help="Local runtime conversation/session identifier.",
    )
    _ = parser.add_argument("--transcript-path", type=Path, help="Override transcript file path.")
    _ = parser.add_argument("--state-dir", type=Path, required=True, help="Bridge state directory.")
    _ = parser.add_argument(
        "--ls-address", help="Override automatic endpoint discovery (host:port)."
    )
    _ = parser.add_argument("--csrf-token", help="Provider local RPC CSRF token.")
    _ = parser.add_argument(
        "--binding-id", required=True, help="Current binding ID for an ordinary attached home."
    )
    _ = parser.add_argument("--pairing-file", type=Path, required=True)
    _ = parser.add_argument(
        "--install-launchd",
        metavar="SUFFIX",
        help="Write the local Antigravity LaunchAgent with this label suffix, without starting it.",
    )
    _ = parser.add_argument(
        "--host-home", type=Path, help="Deployed host home for the LaunchAgent."
    )
    return parser


def _resolve_transcript_path(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> Path:
    if args.transcript_path is not None:
        return args.transcript_path

    return transcript_paths(args.session_id, home=ctx.home_dir)[0]


def make_token_provider(token_file: Path | None, token: str | None) -> Callable[[], str]:
    if token_file is not None:

        def _from_file() -> str:
            token = token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise ValueError(f"Bearer token file {token_file} is empty")
            return token

        _ = _from_file()
        return _from_file

    literal = (token or "").strip()
    if literal:
        return lambda: literal
    raise ValueError("One of --token-file or --token is required")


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


@dataclass(slots=True)
class _CascadeConnection:
    cascade: str
    http: httpx.AsyncClient
    server: AntigravityServer

    async def send(self, text: str, key: str) -> object:
        port = HttpAgyConversationPort(server=self.server, http_client=self.http, timeout_s=8)
        return await port.send_user_message(self.cascade, text, client_message_id=key)


async def _run_attached(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    record = _resolve_transcript_path(args, ctx).resolve(strict=True)
    if record.name != "transcript_full.jsonl" or record.parents[2].name != args.session_id:
        raise ValueError("The full record must belong to the selected Cascade")
    pairing = args.pairing_file.read_text(encoding="utf-8").strip()
    if not pairing:
        raise ValueError("Pairing capability file is empty")

    async with httpx.AsyncClient(trust_env=False) as http:
        server = await wait_for_antigravity_server(lambda: _app_server(args, ctx))
        delivery = _CascadeConnection(args.session_id, http, server)
        mcp = McpStreamableClient(
            args.mcp_url,
            make_token_provider(args.token_file, args.token),
            http,
            agent_uuid=args.agent_uuid,
            binding_id=args.binding_id,
            cascade_id=args.session_id,
            client_pairing=pairing,
        )
        await AttachedSender(
            mcp,
            record.with_name(".meiva-attached-sender.lock"),
            delivery.send,
        ).run()


def _install_launchd(args: _ParsedBridgeArgs, ctx: BridgeCliContext, suffix: str) -> Path:
    if args.token_file is None or args.token is not None:
        raise ValueError("--install-launchd requires a bearer token file")
    if args.ls_address is not None or args.csrf_token is not None:
        raise ValueError("The installed LaunchAgent uses automatic endpoint discovery")
    home = (
        args.host_home.resolve()
        if args.host_home is not None
        else host_home(ctx.environ, user_home=ctx.home_dir).resolve()
    )
    entry = home / "bin" / "node_entry.py"
    if not entry.is_file():
        raise ValueError(f"Deployed Host entrypoint does not exist: {entry}")
    label = f"{BRIDGE_PLIST_PREFIX}antigravity.{validate_node_name(suffix)}"
    state = args.state_dir.resolve()
    program = [
        str(ctx.python_executable),
        str(entry),
        "--home",
        str(home),
        "--module",
        "meiva_meta_harness.external_bridge",
        "--",
        "--mcp-url",
        args.mcp_url,
        "--token-file",
        str(args.token_file.resolve()),
        "--agent-uuid",
        str(UUID(args.agent_uuid)),
        "--binding-id",
        args.binding_id,
        "--pairing-file",
        str(args.pairing_file.resolve()),
        "--session-id",
        args.session_id,
        "--state-dir",
        str(state),
    ]
    if args.transcript_path is not None:
        program.extend(("--transcript-path", str(args.transcript_path.resolve())))
    logs = state / "logs"
    plist = ctx.home_dir / "Library" / "LaunchAgents" / f"{label}.plist"
    meiva_home = home_from_env(ctx.environ, user_home=ctx.home_dir)
    environment = process_environment(
        ProcessKind.EXTERNAL_BRIDGE,
        environ=ctx.environ,
        homes=ProcessHomes(ctx.home_dir.resolve(), home, meiva_home.resolve()),
        launch_facts={},
    )
    rendered = render_unit_plist(
        label=label,
        program_arguments=program,
        working_directory=home,
        stdout_path=logs / f"{label}.stdout.log",
        stderr_path=logs / f"{label}.stderr.log",
        environment=environment,
        lifecycle=unit_lifecycle(ProcessKind.EXTERNAL_BRIDGE),
    )
    logs.mkdir(parents=True, exist_ok=True)
    write_launchd_plist(plist, rendered)
    return plist


def run_cli(argv: Sequence[str], *, ctx: BridgeCliContext) -> int:
    ns = build_parser().parse_args(list(argv))
    args = _ParsedBridgeArgs.model_validate(vars(ns))
    if args.install_launchd is not None:
        _log.info(
            "Installed bridge LaunchAgent %s", _install_launchd(args, ctx, args.install_launchd)
        )
    else:
        asyncio.run(_run_attached(args, ctx))
    return 0
