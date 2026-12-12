from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness import (
    HarnessInput,
    InputInContext,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnStarted,
)
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude import OAUTH_TOKEN_ENV, AuthConfig, BridgeConfig
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.wiring import cli_timezone, explicit_claude_environ
from base.log import logger

# meiva:link base/lm/harness/docs/owner-turn.md

_ENVIRONMENT = frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "TZ",
        "TMPDIR",
        OAUTH_TOKEN_ENV,
    }
)
type OwnerHarnessStatus = Literal["completed", "not_submitted", "unknown"]


@dataclass(frozen=True, slots=True)
class OwnerHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str]
    executable: Path
    provider_home: Path
    model: str | None = None
    reasoning_effort: str | None = None
    initial_session_id: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.harness, Harness) or self.harness is Harness.MEIVA:
            raise ValueError("An owner harness must be an external harness")
        for path in (self.workspace, self.executable, self.provider_home):
            if not path.is_absolute():
                raise ValueError("Owner harness paths must be absolute")
        if not Path(self.environ.get("HOME", "")).is_absolute():
            raise ValueError("Owner harness requires an explicit absolute HOME")
        if self.initial_session_id is not None:
            _ = _require_session_id(self.initial_session_id)


@dataclass(frozen=True, slots=True)
class OwnerHarnessOutcome:
    status: OwnerHarnessStatus
    session_id: str
    detail: str | None = None


class OwnerHarnessStreamError(RuntimeError): ...


@dataclass(slots=True)
class _Observed:
    turn_id: str | None = None
    in_context: bool = False

    async def wait(self, session: ClaudeSession, key: str, expected_session: str) -> TurnCompleted:
        async for event in session.events():
            if isinstance(event, SessionStarted):
                _verify_opened(event, expected_session, session.config.cwd)
            if isinstance(event, SessionFailed):
                raise OwnerHarnessStreamError("Claude's event stream failed")
            if isinstance(event, TurnStarted) and key in event.keys:
                self.turn_id = event.turn_id
            if isinstance(event, InputInContext) and event.key == key:
                self.turn_id, self.in_context = event.turn_id, True
            if isinstance(event, TurnCompleted) and event.turn_id == self.turn_id:
                return self._verify_completion(event, expected_session)
        raise RuntimeError("Claude closed without a matching result")

    def _verify_completion(self, event: TurnCompleted, expected_session: str) -> TurnCompleted:
        if not self.in_context or event.session_id != expected_session:
            raise RuntimeError("Claude did not attribute the result to the submitted input")
        return event


def _verify_opened(event: SessionStarted, session_id: str, workspace: Path) -> None:
    if event.session_id != session_id or (event.cwd is not None and Path(event.cwd) != workspace):
        raise RuntimeError("Claude reported an unexpected session or workspace")


def _require_session_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("Owner harness requires a canonical provider session UUID")
    return value


def _claude(config: OwnerHarnessConfig, clock: SessionClock, *, fresh: str | None) -> ClaudeSession:
    environ = {key: value for key, value in config.environ.items() if key in _ENVIRONMENT}
    settings = BridgeConfig(
        cwd=config.workspace,
        auth=AuthConfig(config_dir=config.provider_home),
        cli_path=resolve_harness_binary(str(config.executable), path_env=environ.get("PATH")),
        cron_timezone=cli_timezone(environ),
        reasoning_effort=config.reasoning_effort,
        new_session_id=fresh,
    )
    if config.model is not None:
        settings = replace(settings, model=config.model)
    return ClaudeSession(
        settings, environ=explicit_claude_environ(environ), binding=SessionBinding(), clock=clock
    )


async def _interrupt(session: ClaudeSession, turn_id: str | None) -> None:
    try:
        async with asyncio.timeout(session.config.cancel_settle_seconds):
            _ = await session.interrupt(turn_id=turn_id)
    except Exception as error:
        logger.opt(exception=error).warning("Owner harness interrupt did not settle")


async def run_owner_turn(
    config: OwnerHarnessConfig,
    input: HarnessInput,
    *,
    resume: str | None,
    timeout_seconds: float,
    clock: SessionClock,
) -> OwnerHarnessOutcome:
    if (
        isinstance(timeout_seconds, bool)
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise ValueError("Owner harness timeout must be finite and positive")
    expected = (
        key_uuid(f"owner-session:{input.key}") if resume is None else _require_session_id(resume)
    )
    if config.harness is not Harness.CLAUDE_CODE:
        return OwnerHarnessOutcome("not_submitted", expected, "unsupported owner harness")
    if refusal := _preflight(config, expected, fresh=resume is None):
        return OwnerHarnessOutcome("unknown", expected, refusal)
    session = _claude(config, clock, fresh=expected if resume is None else None)
    return await _run_session(session, input, resume, expected, timeout_seconds)


def _preflight(config: OwnerHarnessConfig, expected: str, *, fresh: bool) -> str | None:
    if config.workspace.resolve(strict=True) != config.workspace or not config.workspace.is_dir():
        raise ValueError("Owner harness workspace must be an existing canonical directory")
    if not config.provider_home.is_dir():
        raise ValueError("Owner harness provider home must be an existing directory")
    record = project_record_path(config.provider_home, config.workspace, expected)
    if fresh and (record.exists() or record.is_symlink()):
        return "fresh session already has a record"
    if not fresh and not record.is_file():
        return "resume record is missing"
    return None


def _outcome(terminal: TurnCompleted, expected: str) -> OwnerHarnessOutcome:
    if terminal.is_error or terminal.interrupted:
        return OwnerHarnessOutcome("unknown", expected, "provider reported an unsuccessful turn")
    return OwnerHarnessOutcome("completed", expected)


async def _run_session(
    session: ClaudeSession,
    input: HarnessInput,
    resume: str | None,
    expected: str,
    timeout_seconds: float,
) -> OwnerHarnessOutcome:
    observed = _Observed()
    submitted = False
    outcome = OwnerHarnessOutcome("not_submitted", expected)
    try:
        async with asyncio.timeout(timeout_seconds):
            await session.start(resume=resume)
            submitted = True
            await session.deliver((input,))
            outcome = _outcome(await observed.wait(session, input.key, expected), expected)
    except asyncio.CancelledError:
        if submitted:
            await _interrupt(session, observed.turn_id)
        raise
    except Exception as error:
        if submitted:
            await _interrupt(session, observed.turn_id)
        outcome = OwnerHarnessOutcome(
            "unknown" if submitted else "not_submitted", expected, type(error).__name__
        )
    finally:
        try:
            await session.close()
        except Exception as error:
            logger.opt(exception=error).warning("Owner harness shutdown failed")
            outcome = OwnerHarnessOutcome("unknown", expected, "provider shutdown failed")
    if submitted and session.close_isolated is not True:
        return OwnerHarnessOutcome("unknown", expected, "provider process isolation unconfirmed")
    return outcome
