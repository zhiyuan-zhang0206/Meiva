from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.host.env.agent_env import MEIVA_PYTHON_ENV, NETWORK_PROXY_KEYS, OWNER_SDK_SOCKET_ENV
from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness import (
    BridgeEvent,
    HarnessInput,
    InputInContext,
    ProviderRecordProjection,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnFaulted,
    TurnStarted,
)
from base.lm.harness.antigravity import AgySession, AntigravityConfig, resolve_antigravity_cli_model
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude import OAUTH_TOKEN_ENV, AuthConfig, BridgeConfig
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    LocatorMiss,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.wiring import cli_timezone, explicit_claude_environ, open_antigravity_session
from base.log import logger

from .agy_record import AgyTerminalReason
from .codex_record import CodexOwnerRecordError, CodexRecordFloor, capture_codex_record_floor

# meiva:link base/lm/harness/docs/owner-turn.md

OWNER_HARNESS_ENV_KEYS = NETWORK_PROXY_KEYS | frozenset(
    {
        "HOME",
        "PATH",
        "USER",
        "LOGNAME",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "TMPDIR",
        OAUTH_TOKEN_ENV,
    }
)
type _Session = ClaudeSession | CodexSession | AgySession

type OwnerHarnessStatus = Literal["completed", "not_submitted", "unknown"]


@dataclass(frozen=True, slots=True)
class OwnerToolLaunch:
    socket_path: Path
    python: Path
    register: Callable[[int | None], AbstractContextManager[None]]


@dataclass(frozen=True, slots=True)
class OwnerHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str] = field(repr=False)
    executable: Path
    provider_home: Path
    model: str | None = None
    reasoning_effort: str | None = None
    initial_session_id: str | None = None
    tools: OwnerToolLaunch | None = None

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
    session_id: str | None
    detail: str | None = None
    provider_turn_id: str | None = None
    record_floor: ClaudeRecordFloor | None = None
    codex_floor: CodexRecordFloor | None = None
    agy_projection: ProviderRecordProjection | None = None
    agy_stop_reason: AgyTerminalReason | None = None


class OwnerHarnessStreamError(RuntimeError): ...


@dataclass(slots=True)
class _Observed:
    turn_id: str | None = None
    in_context: bool = False
    provider_turn_id: str | None = None

    async def wait(self, session: _Session, key: str, expected_session: str) -> TurnCompleted:
        async for event in session.events():
            if isinstance(event, TurnCompleted) and event.turn_id == self.turn_id:
                return self._verify_completion(event, expected_session)
            self._observe(event, key, expected_session, session.config.cwd)
        raise RuntimeError("Provider closed without a matching result")

    def _observe(
        self, event: BridgeEvent, key: str, expected_session: str, workspace: Path
    ) -> None:
        if isinstance(event, SessionStarted):
            _verify_opened(event, expected_session, workspace)
        if isinstance(event, (SessionFailed, TurnFaulted)):
            raise OwnerHarnessStreamError("Provider event stream reported a failure")
        if isinstance(event, TurnStarted) and key in event.keys:
            self.turn_id, self.provider_turn_id = event.turn_id, event.provider_turn_id
        if isinstance(event, InputInContext) and event.key == key:
            self.turn_id, self.in_context = event.turn_id, True

    def _verify_completion(self, event: TurnCompleted, expected_session: str) -> TurnCompleted:
        if not self.in_context or event.session_id != expected_session:
            raise RuntimeError("The provider did not attribute the result to the submitted input")
        return event


def _verify_opened(event: SessionStarted, session_id: str, workspace: Path) -> None:
    if event.session_id != session_id or (event.cwd is not None and Path(event.cwd) != workspace):
        raise RuntimeError("Provider reported an unexpected session or workspace")


def _require_session_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("Owner harness requires a canonical provider session UUID")
    return value


def _provider_environment(config: OwnerHarnessConfig) -> dict[str, str]:
    environ = {key: value for key, value in config.environ.items() if key in OWNER_HARNESS_ENV_KEYS}
    if config.tools is not None:
        environ[OWNER_SDK_SOCKET_ENV] = str(config.tools.socket_path)
        environ[MEIVA_PYTHON_ENV] = str(config.tools.python)
    return environ


def _claude(config: OwnerHarnessConfig, clock: SessionClock, *, fresh: str | None) -> ClaudeSession:
    environ = _provider_environment(config)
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


def _codex(config: OwnerHarnessConfig, clock: SessionClock) -> CodexSession:
    environ = _provider_environment(config)
    _ = environ.pop(OAUTH_TOKEN_ENV, None)
    environ["CODEX_HOME"] = str(config.provider_home)
    settings = CodexConfig(
        cwd=config.workspace,
        binary=str(config.executable),
        model=config.model,
        reasoning_effort=config.reasoning_effort,
    )
    return CodexSession(settings, environ=environ, binding=SessionBinding(), clock=clock)


def _agy(config: OwnerHarnessConfig, clock: SessionClock) -> AgySession:
    environ = _provider_environment(config)
    _ = environ.pop(OAUTH_TOKEN_ENV, None)
    environ["HOME"] = str(config.provider_home)
    settings = AntigravityConfig(
        cwd=config.workspace, executable=(str(config.executable),), require_output_attribution=True
    )
    if config.model is not None:
        settings = replace(
            settings, model=resolve_antigravity_cli_model(config.model, config.reasoning_effort)
        )
    return open_antigravity_session(
        settings, environ=environ, binding=SessionBinding(), clock=clock
    )


async def _interrupt(session: _Session, turn_id: str | None) -> None:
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
    _validate_directories(config)
    if resume is not None:
        _ = _require_session_id(resume)
    match config.harness:
        case Harness.CLAUDE_CODE:
            return await _run_claude(config, input, resume, timeout_seconds, clock)
        case Harness.CODEX:
            return await _run_session(
                _codex(config, clock),
                input,
                resume,
                resume,
                timeout_seconds,
                codex_home=config.provider_home if resume is not None else None,
                tools=config.tools,
            )
        case Harness.ANTIGRAVITY:
            return await _run_session(
                _agy(config, clock), input, resume, resume, timeout_seconds, tools=config.tools
            )
        case _:
            return OwnerHarnessOutcome("not_submitted", resume, "unsupported owner harness")


def _validate_directories(config: OwnerHarnessConfig) -> None:
    if config.workspace.resolve(strict=True) != config.workspace or not config.workspace.is_dir():
        raise ValueError("Owner harness workspace must be an existing canonical directory")
    if not config.provider_home.is_dir():
        raise ValueError("Owner harness provider home must be an existing directory")


async def _run_claude(
    config: OwnerHarnessConfig,
    input: HarnessInput,
    resume: str | None,
    timeout_seconds: float,
    clock: SessionClock,
) -> OwnerHarnessOutcome:
    expected = resume or key_uuid(f"owner-session:{input.key}")
    floor = None
    if resume is None:
        record = project_record_path(config.provider_home, config.workspace, expected)
        if record.exists() or record.is_symlink():
            return OwnerHarnessOutcome("unknown", expected, "fresh session already has a record")
    else:
        floor = await asyncio.to_thread(
            capture_claude_record_floor, config.provider_home, config.workspace, resume
        )
        if isinstance(floor, LocatorMiss):
            return OwnerHarnessOutcome(
                "unknown", expected, f"unproved resume record: {floor.reason}"
            )
    session = _claude(config, clock, fresh=expected if resume is None else None)
    outcome = await _run_session(
        session, input, resume, expected, timeout_seconds, tools=config.tools
    )
    return replace(outcome, record_floor=floor)


def _outcome(
    terminal: TurnCompleted, expected: str, observed: _Observed, *, agy: bool
) -> OwnerHarnessOutcome:
    if agy:
        reason = _agy_stop_reason(terminal)
        if reason is None or terminal.record_projection is None:
            return OwnerHarnessOutcome(
                "unknown", expected, "Antigravity stop has no native projection"
            )
        return OwnerHarnessOutcome(
            "completed", expected, agy_projection=terminal.record_projection, agy_stop_reason=reason
        )
    if terminal.is_error or terminal.interrupted:
        return OwnerHarnessOutcome("unknown", expected, "provider reported an unsuccessful turn")
    return OwnerHarnessOutcome("completed", expected, provider_turn_id=observed.provider_turn_id)


def _agy_stop_reason(terminal: TurnCompleted) -> AgyTerminalReason | None:
    if terminal.interrupted:
        return None
    match terminal.stop_reason:
        case "end_turn" if terminal.permission_denials:
            return "permission_denied"
        case "end_turn" if not terminal.is_error:
            return "end_turn"
        case "refusal" | "max_tokens" | "max_turn_requests" as reason:
            return reason
        case _:
            return None


async def _run_session(
    session: _Session,
    input: HarnessInput,
    resume: str | None,
    expected: str | None,
    timeout_seconds: float,
    *,
    codex_home: Path | None = None,
    tools: OwnerToolLaunch | None = None,
) -> OwnerHarnessOutcome:
    observed = _Observed()
    submitted = False
    codex_floor = None
    outcome = OwnerHarnessOutcome("not_submitted", expected)
    try:
        async with asyncio.timeout(timeout_seconds):
            await session.start(resume=resume)
            expected = _opened_identity(session, expected)
            if codex_home is not None:
                codex_floor = await _capture_opened_codex(session, codex_home, expected)
            with tools.register(session.cli_pid) if tools is not None else nullcontext():
                submitted = True
                await session.deliver((input,))
                terminal = await observed.wait(session, input.key, expected)
            outcome = _outcome(terminal, expected, observed, agy=isinstance(session, AgySession))
    except asyncio.CancelledError:
        if submitted:
            await _interrupt(session, observed.turn_id)
        raise
    except CodexOwnerRecordError as error:
        outcome = OwnerHarnessOutcome("unknown", expected, str(error))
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
    return replace(outcome, codex_floor=codex_floor)


async def _capture_opened_codex(session: _Session, home: Path, expected: str) -> CodexRecordFloor:
    if not isinstance(session, CodexSession) or session.opened_rollout_path is None:
        raise CodexOwnerRecordError("Codex app-server did not identify the opened rollout")
    return await asyncio.to_thread(
        capture_codex_record_floor, home, expected, opened_rollout_path=session.opened_rollout_path
    )


def _opened_identity(session: _Session, expected: str | None) -> str:
    opened = session.session_id
    if opened is not None:
        if expected is not None and opened != expected:
            raise RuntimeError("Provider opened a different session")
        return _require_session_id(opened)
    if isinstance(session, ClaudeSession) and expected is not None:
        return expected
    raise RuntimeError("Provider did not open a session")
