from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict

from base.lm.harness.antigravity.rpc import HttpAgyConversationPort, read_trajectory

from .core import (
    BridgeStateStore,
    CommandRunner,
    ExternalBridgeConfig,
    ExternalBridgeService,
    LaunchdOptions,
    McpStreamableClient,
    install_launchd_plist,
    launchctl_activation_command,
    load_launchd_plist,
    node_entry_script,
    plist_label,
)
from .core.attached_sender import AttachedSender
from .providers import (
    SUPPORTED_PROVIDERS,
    ProviderBuildOptions,
    build_provider_adapter,
    default_transcript_path,
)


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path
    python_executable: str
    clock: Callable[[], datetime]
    make_uuid: Callable[[], str]
    uid: int | None = None
    run_command: CommandRunner | None = None


class _ParsedBridgeArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    provider: str = "antigravity"
    mcp_url: str
    token_file: Path | None = None
    token: str | None = None
    agent_alias: int | None = None
    agent_uuid: str | None = None
    label: str | None = None
    session_id: str
    transcript_path: Path | None = None
    app_data_dir: Path | None = None
    state_dir: Path
    ls_address: str | None = None
    csrf_token: str | None = None
    binding_id: str | None = None
    pairing_file: Path | None = None
    ack_timing: Literal["before", "after"] = "after"
    poll_interval: float = 0.5
    no_auto_display: bool = False
    from_end: bool = False
    install_launchd: bool = False
    load: bool = False
    launch_agents_dir: Path | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m services.external_bridge",
        description="Standalone client bridge connecting an external coding runtime to Meiva MCP.",
    )
    _ = parser.add_argument(
        "--provider",
        default="antigravity",
        help=f"External runtime provider ({', '.join(SUPPORTED_PROVIDERS)}).",
    )
    _ = parser.add_argument(
        "--mcp-url", required=True, help="Meiva External MCP /mcp endpoint URL."
    )
    _ = parser.add_argument(
        "--token-file", type=Path, help="File containing the Meiva bearer token."
    )
    _ = parser.add_argument("--token", help="Literal Meiva bearer token (prefer --token-file).")
    _ = parser.add_argument("--agent-alias", type=int, help="Existing Meiva external agent alias.")
    _ = parser.add_argument(
        "--agent-uuid",
        help="UUID of an existing Meiva agent.",
    )
    _ = parser.add_argument("--label", help="Label for registering a new Meiva agent.")
    _ = parser.add_argument(
        "--session-id",
        "--conversation-id",
        dest="session_id",
        required=True,
        help="Local runtime conversation/session identifier.",
    )
    _ = parser.add_argument("--transcript-path", type=Path, help="Override transcript file path.")
    _ = parser.add_argument("--app-data-dir", type=Path, help="Provider app data root directory.")
    _ = parser.add_argument("--state-dir", type=Path, required=True, help="Bridge state directory.")
    _ = parser.add_argument("--ls-address", help="Provider local RPC address (host:port).")
    _ = parser.add_argument("--csrf-token", help="Provider local RPC CSRF token.")
    _ = parser.add_argument(
        "--binding-id", help="Current binding ID for an ordinary attached home."
    )
    _ = parser.add_argument("--pairing-file", type=Path, help="Opaque pairing capability file.")
    _ = parser.add_argument(
        "--ack-timing",
        choices=("before", "after"),
        default="after",
        help="Whether to ack Meiva inbox items before or after local wake delivery.",
    )
    _ = parser.add_argument(
        "--poll-interval",
        type=float,
        default=0.5,
        help="Seconds between incremental transcript projection passes.",
    )
    _ = parser.add_argument(
        "--no-auto-display",
        action="store_true",
        help="Disable automatic display_to_user fallback when the agent ends a turn without calling it.",
    )
    _ = parser.add_argument(
        "--from-end",
        action="store_true",
        help="Start tailing the transcript from the current end of file when no prior cursor is saved.",
    )
    _ = parser.add_argument(
        "--install-launchd",
        action="store_true",
        help="Install a macOS LaunchAgent plist and exit without starting the loop.",
    )
    _ = parser.add_argument(
        "--load",
        action="store_true",
        help="Bootstrap and kickstart the LaunchAgent via launchctl after --install-launchd.",
    )
    _ = parser.add_argument(
        "--launch-agents-dir", type=Path, help="Override ~/Library/LaunchAgents."
    )
    return parser


def _resolve_transcript_path(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> Path:
    if args.transcript_path is not None:
        return args.transcript_path
    return default_transcript_path(
        args.provider,
        args.session_id,
        app_data_dir=args.app_data_dir,
        home_dir=ctx.home_dir,
    )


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


def _install_launchd(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> tuple[Path, str]:
    if args.token_file is None:
        raise ValueError("--install-launchd requires --token-file")
    agent_id = args.agent_uuid or args.agent_alias
    label_arg = args.label.strip() if args.label and args.label.strip() else None
    host_home = ctx.home_dir / ".meiva" / "host"
    entry = node_entry_script(host_home)
    if not entry.is_file():
        raise ValueError(
            f"--install-launchd launches the bridge through the deployed host's {entry}, "
            f"which does not exist; deploy a Meiva host on this machine first"
        )
    launch_dir = args.launch_agents_dir or (ctx.home_dir / "Library" / "LaunchAgents")
    options = LaunchdOptions(
        python_executable=ctx.python_executable,
        host_home=host_home,
        provider=args.provider,
        mcp_url=args.mcp_url,
        token_file=args.token_file,
        agent_id=agent_id,
        session_id=args.session_id,
        state_dir=args.state_dir,
        label=label_arg,
        transcript_path=args.transcript_path,
        endpoint=args.ls_address,
        start_from_end=args.from_end,
    )
    target = install_launchd_plist(options, launch_agents_dir=launch_dir)
    return target, plist_label(args.provider, agent_id or args.state_dir.name)


async def _run_service_async(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    transcript_path = _resolve_transcript_path(args, ctx)
    token_provider = _make_token_provider(args, ctx.environ)
    async with httpx.AsyncClient(trust_env=False) as http_client:
        adapter = build_provider_adapter(
            ProviderBuildOptions(
                provider=args.provider,
                make_uuid=ctx.make_uuid,
                ls_address=args.ls_address,
                csrf_token=args.csrf_token,
                environ=ctx.environ,
                http_client=http_client,
                home_dir=ctx.home_dir,
                app_data_dir=ctx.home_dir / ".gemini" / "antigravity",
            )
        )
        config = ExternalBridgeConfig(
            mcp_url=args.mcp_url,
            agent_alias=args.agent_alias,
            agent_uuid=args.agent_uuid,
            label=args.label,
            session_id=args.session_id,
            transcript_path=transcript_path,
            poll_interval_s=args.poll_interval,
            ack_timing=args.ack_timing,
            auto_display_final=not args.no_auto_display,
            start_from_end=args.from_end,
        )
        mcp = McpStreamableClient(
            mcp_url=args.mcp_url,
            token_provider=token_provider,
            http_client=http_client,
        )
        state_store = BridgeStateStore(args.state_dir / "bridge_state.json")
        service = ExternalBridgeService(
            config=config,
            mcp=mcp,
            adapter=adapter,
            state_store=state_store,
            clock=ctx.clock,
            make_uuid=ctx.make_uuid,
        )
        await service.run()


async def _run_attached(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    if (
        args.provider != "antigravity"
        or not args.agent_uuid
        or not args.ls_address
        or not args.binding_id
        or args.pairing_file is None
    ):
        raise ValueError("The attached sender requires AGY, UUID, endpoint, binding and pairing")
    record = _resolve_transcript_path(args, ctx).resolve(strict=True)
    if record.name != "transcript_full.jsonl" or record.parents[2].name != args.session_id:
        raise ValueError("The full record must belong to the selected Cascade")
    pairing = args.pairing_file.read_text(encoding="utf-8").strip()
    if not pairing:
        raise ValueError("Pairing capability file is empty")
    async with httpx.AsyncClient(trust_env=False) as http:
        port = HttpAgyConversationPort.from_endpoint(
            ls_address=args.ls_address,
            csrf_token=args.csrf_token,
            environ=ctx.environ,
            http_client=http,
            timeout_s=8,
        )
        server = port.server
        if server is None or not server.csrf_token:
            raise ValueError("The attached sender requires an authenticated fixed app endpoint")

        async def send(text: str, key: str) -> object:
            return await port.send_user_message(args.session_id, text, client_message_id=key)

        async def witnessed(key: str) -> bool:
            async with asyncio.timeout(8):
                trajectory = await read_trajectory(
                    server, args.session_id, timeout=8, client=http, max_bytes=32 * 1024 * 1024
                )
            return trajectory.client_message_ids().count(key) == 1

        mcp = McpStreamableClient(
            args.mcp_url,
            _make_token_provider(args, ctx.environ),
            http,
            agent_uuid=args.agent_uuid,
            binding_id=args.binding_id,
            cascade_id=args.session_id,
            client_pairing=pairing,
        )
        scope = sha256(f"{server.address}\0{args.session_id}\0{record}".encode()).hexdigest()
        await AttachedSender(
            mcp,
            scope,
            args.state_dir / "send-slot.json",
            record.with_name(".meiva-attached-sender.lock"),
            send,
            witnessed,
        ).run()


def run_cli(argv: Sequence[str], *, ctx: BridgeCliContext) -> int:
    ns = build_parser().parse_args(list(argv))
    args = _ParsedBridgeArgs.model_validate(vars(ns))
    if args.agent_uuid is not None and args.agent_alias is not None:
        raise ValueError("Choose --agent-uuid or --agent-alias")
    if args.load and not args.install_launchd:
        raise ValueError("--load requires --install-launchd")
    if args.binding_id is not None or args.pairing_file is not None:
        if args.install_launchd or args.ack_timing != "after":
            raise ValueError(
                "The attached sender requires an operator-owned supervisor and app-first ACK"
            )
        asyncio.run(_run_attached(args, ctx))
        return 0
    if args.install_launchd:
        target, label = _install_launchd(args, ctx)
        if args.load:
            if ctx.uid is None or ctx.run_command is None:
                raise RuntimeError("--load requires uid and run_command in BridgeCliContext")
            service_target = load_launchd_plist(
                target,
                label=label,
                uid=ctx.uid,
                run_command=ctx.run_command,
            )
            _ = sys.stdout.write(
                f"Installed and loaded LaunchAgent {label} ({service_target}) at {target}\n"
            )
            return 0
        activation_cmd = launchctl_activation_command(target, label, uid=ctx.uid)
        _ = sys.stdout.write(
            f"Installed LaunchAgent {label} at {target}\nTo load: {activation_cmd}\n"
        )
        return 0
    asyncio.run(_run_service_async(args, ctx))
    return 0
