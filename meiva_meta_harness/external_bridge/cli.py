from __future__ import annotations

import argparse
import asyncio
import logging
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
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
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender, sender_lock
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient
from meiva_meta_harness.external_bridge.core.state import open_state

_log = logging.getLogger(__name__)
_LABEL_SUFFIX = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path
    python_executable: Path
    darwin: bool


class _ParsedBridgeArgs(BaseModel):
    model_config = ConfigDict(extra="ignore")

    bridge_url: str
    token_file: Path
    agent_uuid: str
    ls_address: str | None = None
    binding_id: str
    generation: int
    pairing_file: Path
    session_id: str
    transcript_path: Path | None = None
    state_dir: Path
    csrf_token: str | None = None
    install_launchd: str | None = None


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m meiva_meta_harness.external_bridge",
        description="Connect one selected Antigravity session to its Meiva Host.",
    )
    _ = parser.add_argument(
        "--bridge-url", required=True, help="Meiva Host /bridge/v1 endpoint URL."
    )
    _ = parser.add_argument(
        "--token-file", type=Path, required=True, help="File containing the isolated daemon bearer."
    )
    _ = parser.add_argument("--agent-uuid", required=True)
    _ = parser.add_argument(
        "--session-id",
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
    _ = parser.add_argument("--generation", type=int, required=True)
    _ = parser.add_argument("--pairing-file", type=Path, required=True)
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


def _binding(args: _ParsedBridgeArgs) -> BridgeBinding:
    return BridgeBinding(
        agent_uuid=UUID(args.agent_uuid),
        binding_id=args.binding_id,
        generation=args.generation,
        provider=Harness.ANTIGRAVITY.value,
        native_session_id=args.session_id,
    )


async def _run_attached(args: _ParsedBridgeArgs, ctx: BridgeCliContext) -> None:
    binding = _binding(args)
    record = _resolve_transcript_path(args, ctx).resolve(strict=True)
    if record.name != "transcript_full.jsonl" or record.parents[2].name != args.session_id:
        raise ValueError("The full record must belong to the selected Cascade")
    pairing = args.pairing_file.read_text(encoding="utf-8").strip()
    if not pairing:
        raise ValueError("Pairing capability file is empty")
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    state_path = args.state_dir / f"{binding.binding_id}.{binding.generation}.db"
    with sender_lock(record.with_name(".meiva-attached-sender.lock")):
        state = open_state(state_path, binding, darwin=ctx.darwin)
        async with httpx.AsyncClient(trust_env=False) as http:
            bridge = BridgeClient(
                args.bridge_url, binding, make_token_provider(args.token_file), pairing, http
            )

            async def connect() -> AntigravityServer:
                return await _app_server(args, ctx)

            server = await wait_for_antigravity_server(connect)
            session = AntigravitySession(args.session_id, http, connect, server=server)
            await AttachedSender(
                bridge, state, AntigravityRecord(record), session.send, session.observe
            ).run()


def _install_launchd(args: _ParsedBridgeArgs, ctx: BridgeCliContext, suffix: str) -> Path:
    binding = _binding(args)
    if args.ls_address is not None or args.csrf_token is not None:
        raise ValueError("The installed LaunchAgent uses automatic endpoint discovery")
    if _LABEL_SUFFIX.fullmatch(suffix) is None or ".." in suffix:
        raise ValueError(f"Invalid bridge label suffix: {suffix!r}")
    label = f"io.meiva.bridge.antigravity.{suffix}"
    state = args.state_dir.resolve()
    program = [
        str(ctx.python_executable.parent.resolve() / ctx.python_executable.name),
        "-I",
        "-B",
        "-u",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.external_bridge",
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
        "--session-id",
        args.session_id,
        "--state-dir",
        str(state),
    ]
    if args.transcript_path is not None:
        program.extend(("--transcript-path", str(args.transcript_path.resolve())))
    logs = state / "logs"
    plist = ctx.home_dir / "Library" / "LaunchAgents" / f"{label}.plist"
    environment = {key: value for key, value in ctx.environ.items() if key in BASE_OS_KEYS}
    environment["HOME"] = str(ctx.home_dir.resolve())
    rendered = render_unit_plist(
        label=label,
        program_arguments=program,
        working_directory=state,
        stdout_path=logs / f"{label}.stdout.log",
        stderr_path=logs / f"{label}.stderr.log",
        environment=environment,
        lifecycle=SERVICE_UNIT_LIFECYCLE,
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
