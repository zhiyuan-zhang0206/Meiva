"""Run one official Claude Code `stream-json` resume turn for an unowned session."""

from __future__ import annotations

import shutil
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from base.api_contracts.harness.model.reasoning_effort import EFFORT_VOCAB
from base.lm.harness.claude.delivery import key_uuid, user_message
from base.lm.harness.claude.frames import MAX_FRAME_BYTES, TransportClosedError
from base.lm.harness.claude.options import build_child_env
from base.lm.harness.claude.transport import ClaudeSubprocessTransport
from base.lm.harness.delivery import HarnessInput


def validate_claude_effort(effort: str | None) -> str | None:
    if effort is None:
        return None
    cleaned = effort.strip()
    if not cleaned:
        return None
    if cleaned not in EFFORT_VOCAB:
        raise ValueError(f"Unknown Claude reasoning effort: {cleaned!r}")
    return cleaned


def resolve_claude_binary(
    explicit: Path | None,
    *,
    home_dir: Path,
    environ: Mapping[str, str],
) -> Path:
    if explicit is not None:
        if not explicit.is_file():
            raise FileNotFoundError(f"Claude CLI binary not found: {explicit}")
        return explicit.resolve()
    found = shutil.which("claude", path=environ.get("PATH"))
    if found is not None:
        return Path(found).resolve()
    local_bin = home_dir / ".local" / "bin" / "claude"
    if local_bin.is_file():
        return local_bin.resolve()
    raise FileNotFoundError("Claude CLI binary ('claude') not found on PATH or ~/.local/bin")


def build_resume_argv(
    cli_path: str,
    session_id: str,
    *,
    model: str | None = None,
    reasoning_effort: str | None = None,
    permission_mode: str | None = None,
) -> tuple[str, ...]:
    """Build official `--print --resume=<id> stream-json` argv without overriding session defaults."""
    if not session_id.strip():
        raise ValueError("session_id must be non-empty")
    argv = [
        cli_path,
        "--print",
        "--output-format",
        "stream-json",
        "--input-format",
        "stream-json",
        "--verbose",
        "--replay-user-messages",
        f"--resume={session_id}",
    ]
    if model is not None and model.strip():
        argv.extend(("--model", model.strip()))
    effort = validate_claude_effort(reasoning_effort)
    if effort is not None:
        argv.extend(("--effort", effort))
    if permission_mode is not None and permission_mode.strip():
        argv.extend(("--permission-mode", permission_mode.strip()))
    return tuple(argv)


@dataclass(frozen=True, slots=True)
class ClaudeResumeOptions:
    cli_path: Path
    session_id: str
    environ: Mapping[str, str]
    model: str | None = None
    reasoning_effort: str | None = None
    permission_mode: str | None = None
    max_buffer_size: int = MAX_FRAME_BYTES


def _is_user_echo(frame: Mapping[str, object], expected_uuid: str) -> bool:
    return frame.get("type") == "user" and frame.get("uuid") == expected_uuid


class ResumeTransport(Protocol):
    async def start(self) -> None: ...
    async def write(self, message: Mapping[str, object]) -> None: ...
    def messages(self) -> AsyncIterator[dict[str, object]]: ...
    async def close(self) -> None: ...


class ResumeTransportFactory(Protocol):
    def __call__(
        self,
        argv: tuple[str, ...],
        *,
        cwd: Path,
        environ: Mapping[str, str],
        max_buffer_size: int,
    ) -> ResumeTransport: ...


async def run_resume_turn(
    options: ClaudeResumeOptions,
    *,
    cwd: Path,
    harness_input: HarnessInput,
    on_admitted: Callable[[], Awaitable[None]],
    on_activity: Callable[[], None] | None = None,
    transport_factory: ResumeTransportFactory = ClaudeSubprocessTransport,
) -> None:
    """Spawn `claude --resume=<id> stream-json`, deliver one input, and wait for EOF."""
    argv = build_resume_argv(
        str(options.cli_path),
        options.session_id,
        model=options.model,
        reasoning_effort=options.reasoning_effort,
        permission_mode=options.permission_mode,
    )
    env = build_child_env(options.environ, cwd=cwd)
    transport = transport_factory(
        argv,
        cwd=cwd,
        environ=env,
        max_buffer_size=options.max_buffer_size,
    )
    expected_uuid = key_uuid(harness_input.key)
    admitted = False
    saw_result = False
    await transport.start()
    try:
        await transport.write(user_message(harness_input))
        async for frame in transport.messages():
            if not admitted and _is_user_echo(frame, expected_uuid):
                admitted = True
                await on_admitted()
            if on_activity is not None:
                on_activity()
            if frame.get("type") == "result":
                saw_result = True
                break
        if not admitted:
            raise TransportClosedError(
                "Claude CLI exited before echoing the submitted message UUID"
            )
        if not saw_result:
            raise TransportClosedError("Claude CLI exited before emitting a result frame")
    finally:
        await transport.close()
