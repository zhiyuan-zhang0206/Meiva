from __future__ import annotations

import argparse
import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict

from base.api_contracts.live_chat import AttachedRunStatus
from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    HttpAgyConversationPort,
    antigravity_rpc,
    discover_antigravity_server,
    read_cascade_running,
    read_trajectory,
    wait_for_antigravity_server,
)
from base.lm.harness.antigravity.trajectory import AgyInterfaceError
from base.lm.harness.antigravity.transcript.snapshot import transcript_paths

from .core.attached_sender import AttachedSender
from .core.mcp_client import McpStreamableClient


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path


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


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m services.external_bridge",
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
    return parser


def _resolve_transcript_path(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> Path:
    if args.transcript_path is not None:
        return args.transcript_path

    return transcript_paths(args.session_id, home=ctx.home_dir)[0]


def _make_token_provider(args: _ParsedBridgeArgs, environ: Mapping[str, str]) -> Callable[[], str]:
    token_file = args.token_file
    if token_file is not None:

        def _from_file() -> str:
            token = token_file.read_text(encoding="utf-8").strip()
            if not token:
                raise ValueError(f"Bearer token file {token_file} is empty")
            return token

        _ = _from_file()
        return _from_file

    literal = (args.token or environ.get("MEIVA_MCP_TOKEN") or "").strip()
    if literal:
        return lambda: literal
    raise ValueError("One of --token-file, --token, or MEIVA_MCP_TOKEN is required")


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
    discover: Callable[[], Awaitable[AntigravityServer]]
    server: AntigravityServer | None = None

    async def reconnect(self) -> None:
        self.server = None
        _ = await self._endpoint()

    async def _endpoint(self) -> AntigravityServer:
        if (server := self.server) is None:
            server = await self.discover()
            self.server = server
        return server

    async def send(self, text: str, key: str) -> object:
        port = HttpAgyConversationPort(
            server=await self._endpoint(), http_client=self.http, timeout_s=8
        )
        return await port.send_user_message(self.cascade, text, client_message_id=key)

    async def witnessed(self, key: str) -> bool:
        server = await self._endpoint()
        try:
            trajectory = await read_trajectory(
                server, self.cascade, timeout=8, client=self.http, max_bytes=32 * 1024 * 1024
            )
        except (OSError, httpx.HTTPError, RuntimeError, ValueError):
            self.server = None
            raise
        count = trajectory.client_message_ids().count(key)
        if count > 1:
            raise AgyInterfaceError("App admission key is ambiguous")
        return count == 1

    async def read_status(self) -> AttachedRunStatus:
        server = await self._endpoint()
        try:
            async with asyncio.timeout(8):
                live = await read_cascade_running(server, self.cascade, timeout=8, client=self.http)
        except Exception:
            self.server = None
            raise
        return "running" if live else "idle"


async def _run_attached(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    record = _resolve_transcript_path(args, ctx).resolve(strict=True)
    if record.name != "transcript_full.jsonl" or record.parents[2].name != args.session_id:
        raise ValueError("The full record must belong to the selected Cascade")
    pairing = args.pairing_file.read_text(encoding="utf-8").strip()
    if not pairing:
        raise ValueError("Pairing capability file is empty")
    discovery = asyncio.Lock()

    async def resolve() -> AntigravityServer:
        async with discovery:
            return await wait_for_antigravity_server(lambda: _app_server(args, ctx))

    async with httpx.AsyncClient(trust_env=False) as http:
        server = await resolve()
        delivery = _CascadeConnection(args.session_id, http, resolve, server)
        status = _CascadeConnection(args.session_id, http, resolve, server)
        mcp = McpStreamableClient(
            args.mcp_url,
            _make_token_provider(args, ctx.environ),
            http,
            agent_uuid=args.agent_uuid,
            binding_id=args.binding_id,
            cascade_id=args.session_id,
            client_pairing=pairing,
        )
        await AttachedSender(
            mcp,
            args.state_dir / "send-slot.json",
            record.with_name(".meiva-attached-sender.lock"),
            delivery.send,
            delivery.witnessed,
            delivery.reconnect,
        ).run(read_status=status.read_status)


def run_cli(argv: Sequence[str], *, ctx: BridgeCliContext) -> int:
    ns = build_parser().parse_args(list(argv))
    args = _ParsedBridgeArgs.model_validate(vars(ns))
    asyncio.run(_run_attached(args, ctx))
    return 0
