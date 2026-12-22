"""One Bridge process per machine: it serves every session this machine's Host has claimed."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import httpx
from pydantic import BaseModel, ConfigDict

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding
from meiva_meta_harness.external_bridge.antigravity_cli import AntigravityEndpoint, run_antigravity
from meiva_meta_harness.external_bridge.claude_cli import ClaudeEndpoint, run_claude
from meiva_meta_harness.external_bridge.codex_cli import CodexEndpoint, run_codex
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.claude.sessions import claude_home_dir
from meiva_meta_harness.external_bridge.core.codex_socket import codex_home_dir, codex_servers
from meiva_meta_harness.external_bridge.core.follow import follow_bindings


@dataclass(frozen=True, slots=True)
class BridgeCliContext:
    environ: Mapping[str, str]
    home_dir: Path
    uid: int
    clock: Callable[[], float]
    pid: int


class _BridgeArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bridge_url: str
    token_file: Path
    state_dir: Path


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="meiva-external-bridge",
        description="Connect this machine's claimed sessions to its Meiva Host.",
    )
    _ = parser.add_argument(
        "--bridge-url", required=True, help="Meiva Host /bridge/v1 endpoint URL."
    )
    _ = parser.add_argument(
        "--token-file", type=Path, required=True, help="This machine's local MCP token file."
    )
    _ = parser.add_argument("--state-dir", type=Path, required=True, help="Bridge state directory.")
    return parser


def make_token_provider(token_file: Path) -> Callable[[], str]:
    def read() -> str:
        token = token_file.read_text(encoding="utf-8").strip()
        if not token:
            raise ValueError(f"Token file is empty: {token_file}")
        return token

    return read


def record_home(provider: str, ctx: BridgeCliContext) -> Path:
    """Where the provider's CLI keeps its session records on this machine."""
    match Harness(provider):
        case Harness.CLAUDE_CODE:
            return claude_home_dir(ctx.home_dir, ctx.environ).absolute()
        case Harness.CODEX:
            return codex_home_dir(ctx.home_dir, ctx.environ)
        case Harness.ANTIGRAVITY:
            return ctx.home_dir
        case _:
            raise ValueError(f"The Bridge has no {provider} sessions")


async def _serve_session(
    host: BridgeHost, state_dir: Path, ctx: BridgeCliContext, binding: BridgeBinding
) -> None:
    bridge = BridgeClient(host, binding, record_home(binding.provider, ctx))
    match Harness(binding.provider):
        case Harness.CLAUDE_CODE:
            claude = ClaudeEndpoint(ctx.home_dir, ctx.environ, ctx.clock, ctx.pid)
            await run_claude(bridge, claude, state_dir)
        case Harness.CODEX:
            servers = partial(codex_servers, state_dir, home_dir=ctx.home_dir, environ=ctx.environ)
            codex = CodexEndpoint(ctx.uid, servers, ctx.clock)
            await run_codex(bridge, codex, state_dir)
        case Harness.ANTIGRAVITY:
            antigravity = AntigravityEndpoint(ctx.home_dir, ctx.clock)
            await run_antigravity(bridge, antigravity, state_dir)
        case _:
            raise ValueError(f"The Bridge has no {binding.provider} sessions")


async def _run(args: _BridgeArgs, ctx: BridgeCliContext) -> None:
    args.state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with httpx.AsyncClient(trust_env=False) as http:
        host = BridgeHost(args.bridge_url, make_token_provider(args.token_file), http)
        await follow_bindings(host.bindings, partial(_serve_session, host, args.state_dir, ctx))


def run_cli(argv: Sequence[str], *, ctx: BridgeCliContext) -> int:
    args = _BridgeArgs.model_validate(vars(build_parser().parse_args(list(argv))))
    asyncio.run(_run(args, ctx))
    return 0
