"""Wire a standalone Claude Code External Bridge (Option B) to its selected session."""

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
    session_id: str
    home_dir: Path
    environ: Mapping[str, str]
    darwin: bool
    transcript_path: Path | None = None
    cwd: Path | None = None
    claude_bin: Path | None = None
    model: str | None = None
    reasoning_effort: str | None = None
    permission_mode: str | None = None

    def __post_init__(self) -> None:
        _ = validate_session_id(self.session_id)


async def run_claude(
    bridge: BridgeClient,
    endpoint: ClaudeEndpoint,
    state_dir: Path,
    *,
    clock: Callable[[], float] | None = None,
) -> None:
    binding = bridge.binding
    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = state_dir / f"claude-{binding.binding_id}.{binding.generation}.db"
    claude_home = claude_home_dir(endpoint.home_dir, endpoint.environ)

    def resume_options() -> ClaudeResumeOptions:
        cli_path = resolve_claude_binary(
            endpoint.claude_bin, home_dir=endpoint.home_dir, environ=endpoint.environ
        )
        return ClaudeResumeOptions(
            cli_path=cli_path,
            session_id=endpoint.session_id,
            environ=endpoint.environ,
            model=endpoint.model,
            reasoning_effort=endpoint.reasoning_effort,
            permission_mode=endpoint.permission_mode,
        )

    with sender_lock(path.with_suffix(".lock")):
        state = open_state(path, binding, darwin=endpoint.darwin)
        await ClaudeSender(
            bridge,
            state,
            claude_home,
            endpoint.session_id,
            resume_options,
            explicit_transcript=endpoint.transcript_path,
            explicit_cwd=endpoint.cwd,
            clock=clock,
        ).run()
