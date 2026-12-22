"""Serve one claimed Antigravity Cascade through the running app's local RPC endpoint."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx

from base.lm.harness.antigravity.rpc import (
    AntigravityServer,
    antigravity_rpc,
    discover_antigravity_server,
    wait_for_antigravity_server,
)
from base.lm.harness.antigravity.transcript import (
    app_record_root,
    cli_record_root,
    record_paths,
)

from .core.antigravity_record import AntigravityRecord
from .core.antigravity_session import AntigravitySession
from .core.attached_sender import AttachedSender, sender_lock
from .core.bridge_client import BridgeClient
from .core.state import open_state


@dataclass(frozen=True, slots=True)
class AntigravityEndpoint:
    home_dir: Path
    darwin: bool
    clock: Callable[[], float]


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


def _full_record(cascade: str, home: Path) -> Path:
    """The Cascade's record, under the desktop app's home or the CLI's."""
    candidates = [
        record_paths(root, cascade)[0] for root in (app_record_root(home), cli_record_root(home))
    ]
    for record in candidates:
        if record.is_file():
            return record.resolve(strict=True)
    raise FileNotFoundError(
        f"No record of Cascade {cascade} at {' or '.join(map(str, candidates))}"
    )


async def run_antigravity(
    bridge: BridgeClient, endpoint: AntigravityEndpoint, state_dir: Path
) -> None:
    binding = bridge.binding
    session_id = binding.native_session_id
    record = _full_record(session_id, endpoint.home_dir)

    async def connect() -> AntigravityServer:
        return await asyncio.to_thread(_discover_cascade, session_id, endpoint.home_dir)

    with sender_lock(record.with_name(".meiva-attached-sender.lock")):
        state = open_state(
            state_dir / f"{binding.binding_id}.{binding.generation}.db",
            binding,
            darwin=endpoint.darwin,
        )
        async with httpx.AsyncClient(trust_env=False) as app:
            session = AntigravitySession(
                session_id,
                app,
                connect,
                server=await wait_for_antigravity_server(connect),
                record_root=record.parents[3],
                clock=endpoint.clock,
            )
            await AttachedSender(
                bridge,
                state,
                AntigravityRecord(record, session_id=session_id, clock=endpoint.clock),
                session.send,
                session.observe,
                active_subagents=lambda: session.last_subagents,
                live_planner_step=lambda: session.last_planner_step_index,
                clock=endpoint.clock,
                send_media=session.send,
            ).run()
