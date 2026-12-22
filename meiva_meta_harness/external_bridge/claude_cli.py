"""Serve one claimed Claude Code session: project its transcript and deliver its Inbox."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from .core.attached_sender import sender_lock
from .core.bridge_client import BridgeClient
from .core.claude.runner import ClaudeResumeOptions, resolve_claude_binary
from .core.claude.sender import ClaudeSender
from .core.claude.sessions import claude_home_dir, validate_session_id
from .core.state import open_state


@dataclass(frozen=True, slots=True)
class ClaudeEndpoint:
    home_dir: Path
    environ: Mapping[str, str]
    darwin: bool
    clock: Callable[[], float]


async def run_claude(bridge: BridgeClient, endpoint: ClaudeEndpoint, state_dir: Path) -> None:
    binding = bridge.binding
    session_id = validate_session_id(binding.native_session_id)
    path = state_dir / f"claude-{binding.binding_id}.{binding.generation}.db"

    def resume_options() -> ClaudeResumeOptions:
        return ClaudeResumeOptions(
            cli_path=resolve_claude_binary(home_dir=endpoint.home_dir, environ=endpoint.environ),
            session_id=session_id,
            environ=endpoint.environ,
        )

    with sender_lock(path.with_suffix(".lock")):
        await ClaudeSender(
            bridge,
            open_state(path, binding, darwin=endpoint.darwin),
            claude_home_dir(endpoint.home_dir, endpoint.environ),
            session_id,
            resume_options,
            clock=endpoint.clock,
        ).run()
