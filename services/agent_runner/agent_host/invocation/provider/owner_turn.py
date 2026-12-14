from __future__ import annotations

import asyncio
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import MEIVA_PYTHON_ENV, NETWORK_PROXY_KEYS, OWNER_SDK_SOCKET_ENV
from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness import (
    BridgeEvent,
    HarnessInput,
    InputInContext,
    ProviderRecordProjection,
    RateLimitObserved,
    SessionFailed,
    SessionStarted,
    TurnCompleted,
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity import AgySession, AntigravityConfig, resolve_antigravity_cli_model
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude import OAUTH_TOKEN_ENV, AuthConfig, BridgeConfig, LocalMcpTools
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.claude.transcript.output_evidence import (
    ClaudeRecordFloor,
    LocatorMiss,
    capture_claude_record_floor,
)
from base.lm.harness.claude.transcript.window import project_record_path
from base.lm.harness.codex import CodexConfig, CodexWorkspacePolicy, CodexWorkspaceSDK
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.harness.session.acp.transport import StdioMcpToolScope
from base.lm.harness.wiring import cli_timezone, explicit_claude_environ, open_antigravity_session
from base.log import logger
from services.agent_runner.agent_host.invocation.owner_turn_types import ExternalHarnessHandoff

from .agy_background_record import AgyBackgroundRecord, prove_agy_background_reply
from .agy_mcp_workspace import PinnedWorkspaceRead
from .agy_record import AgyOwnerRecordError, AgyTerminalReason
from .codex_record import CodexOwnerRecordError, CodexRecordFloor, capture_codex_record_floor
from .owner_peer_mcp import peer_tool_arguments
from .owner_sdk_mcp import (
    OWNER_ASK_TOOL,
    OWNER_CLOSE_QUESTION_TOOL,
    OWNER_MCP_MODULE,
    OWNER_MCP_SERVER_NAME,
    OWNER_SPAWN_ARGUMENT,
    OWNER_SPAWN_TOOL,
    OWNER_TOOL_SUMMARIES,
)
from .reply_stream import REPLY_DRAFT_INSTRUCTION, ProviderReplyDrafts, VisibleDraft
from .work_steps import ProviderWorkSteps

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
_MANAGED_CLAUDE_WORK_TOOLS = (
    "Bash",
    "Edit",
    "Glob",
    "Grep",
    "NotebookEdit",
    "Read",
    "WebFetch",
    "WebSearch",
    "Write",
)
type _Session = ClaudeSession | CodexSession | AgySession

type OwnerHarnessStatus = Literal["completed", "unsealed_stop", "not_submitted", "unknown"]
type ClaudeRateLimitObserver = Callable[[RateLimitObserved], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class OwnerToolLaunch:
    socket_path: Path
    python: Path
    register: Callable[[int | None], AbstractContextManager[None]]
    workspace_mcp: tuple[StdioMcpToolScope, ...] = ()
    owner_mcp: tuple[StdioMcpToolScope, ...] = ()
    may_spawn: bool = False
    may_identify: bool = True
    may_send: bool = True
    peer_tools: tuple[str, ...] = ()
    may_ask: bool = False
    may_close_question: bool = False


@dataclass(frozen=True, slots=True)
class OwnerHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str] = field(repr=False)
    executable: Path
    provider_home: Path
    model: str | None = None
    reasoning_effort: str | None = None
    sdk_disable: tuple[str, ...] = ()
    user_delivery_mode: Literal["naive", "prefix"] = "naive"
    tools: OwnerToolLaunch | None = None
    codex_workspace_tools: bool = False
    managed_claude_credentials: bool = False
    antigravity_workspace_reads: Mapping[str, PinnedWorkspaceRead] = field(
        default_factory=dict[str, PinnedWorkspaceRead]
    )
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None
    harness_skip_permissions: bool = False
    external_handoff: ExternalHarnessHandoff | None = None

    def record_provider_home(self, harness: str) -> Path | None:
        if harness == self.harness.value:
            return self.provider_home
        handoff = self.external_handoff
        return (
            handoff.from_provider_home
            if handoff is not None and harness == handoff.from_harness
            else None
        )

    def __post_init__(self) -> None:
        if not isinstance(self.harness, Harness) or self.harness is Harness.MEIVA:
            raise ValueError("An owner harness must be an external harness")
        if self.antigravity_workspace_reads and self.harness is not Harness.ANTIGRAVITY:
            raise ValueError("Workspace MCP reads require Antigravity")
        if self.codex_workspace_tools and self.harness is not Harness.CODEX:
            raise ValueError("Managed Codex workspace tools require Codex")
        if self.observe_claude_rate_limit is not None and (
            self.harness is not Harness.CLAUDE_CODE or not self.managed_claude_credentials
        ):
            raise ValueError("Claude rate limit observation requires a managed subscription")
        for path in (self.workspace, self.executable, self.provider_home):
            if not path.is_absolute():
                raise ValueError("Owner harness paths must be absolute")
        if not Path(self.environ.get("HOME", "")).is_absolute():
            raise ValueError("Owner harness requires an explicit absolute HOME")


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
    drafts: ProviderReplyDrafts | None = None
    work: ProviderWorkSteps | None = None
    provider_turn_id: str | None = None
    draft_origin: tuple[str, int] | None = None
    draft_input: tuple[str, int] | None = None

    async def wait(
        self,
        session: _Session,
        key: str,
        expected_session: str,
        *,
        events: AsyncIterator[BridgeEvent] | None = None,
        observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
    ) -> TurnCompleted:
        async for event in session.events() if events is None else events:
            if isinstance(event, TurnCompleted) and event.turn_id == self.turn_id:
                return self._verify_completion(event, expected_session)
            self._observe(event, key, expected_session, session.config.cwd)
            if (
                observe_claude_rate_limit is not None
                and isinstance(event, RateLimitObserved)
                and event.session_id == expected_session
            ):
                await observe_claude_rate_limit(event)
            if (origin := self.draft_origin) is None:
                continue
            if self.drafts is not None and self.turn_id == origin[0]:
                self.drafts.observe(event, origin[0], admitted=self.draft_input == origin)
            if self.work is not None:
                await self.work.observe(
                    event,
                    origin,
                    admitted=self.draft_input == origin,
                    current=self.turn_id == origin[0],
                    input_key=key,
                    reply_proven=self.drafts is not None and self.drafts.proves_reply(event),
                )
        raise RuntimeError("Provider closed without a matching result")

    def _observe(
        self, event: BridgeEvent, key: str, expected_session: str, workspace: Path
    ) -> None:
        if isinstance(event, SessionStarted) and (
            event.session_id != expected_session
            or (event.cwd is not None and Path(event.cwd) != workspace)
        ):
            raise RuntimeError("Provider reported an unexpected session or workspace")
        if isinstance(event, (SessionFailed, TurnFaulted)):
            raise OwnerHarnessStreamError("Provider event stream reported a failure")
        if isinstance(event, TurnStarted) and key in event.keys:
            if self.turn_id != event.turn_id:
                self.in_context = False
            self.turn_id, self.provider_turn_id = event.turn_id, event.provider_turn_id
            if self.draft_origin is None and event.origin is TurnOrigin.INPUT:
                self.draft_origin = (event.turn_id, event.generation)
        if isinstance(event, InputInContext) and event.key == key:
            self.turn_id, self.in_context = event.turn_id, True
            self.draft_input = (event.turn_id, event.generation)

    def _verify_completion(self, event: TurnCompleted, expected_session: str) -> TurnCompleted:
        if not self.in_context or event.session_id != expected_session:
            raise RuntimeError("The provider did not attribute the result to the submitted input")
        return event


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


def _claude_sdk_tools(tools: OwnerToolLaunch | None, *, full_access: bool) -> LocalMcpTools | None:
    if tools is None:
        return None
    peer_tools = tools.peer_tools if full_access else ()
    allowed = (
        tuple(
            tool
            for tool, enabled in (
                ("agent_identity", full_access and tools.may_identify),
                ("send_message", full_access and tools.may_send),
                (OWNER_ASK_TOOL, tools.may_ask),
                (OWNER_CLOSE_QUESTION_TOOL, tools.may_close_question),
            )
            if enabled
        )
        + peer_tools
    )
    return (
        LocalMcpTools(
            OWNER_MCP_SERVER_NAME,
            tools.python,
            ("-I", "-m", OWNER_MCP_MODULE, *peer_tool_arguments(peer_tools)),
            ((OWNER_SDK_SOCKET_ENV, str(tools.socket_path)),),
            allowed,
        )
        if allowed
        else None
    )


def _claude(
    config: OwnerHarnessConfig, clock: SessionClock, *, fresh: str | None, live_reply: bool
) -> ClaudeSession:
    environ = _provider_environment(config)
    bypass = config.harness_skip_permissions and not config.managed_claude_credentials
    approve_work_tools = config.harness_skip_permissions and config.managed_claude_credentials
    settings = BridgeConfig(
        cwd=config.workspace,
        auth=AuthConfig(
            config_dir=config.provider_home,
            managed_subscription=config.managed_claude_credentials,
        ),
        cli_path=resolve_harness_binary(str(config.executable), path_env=environ.get("PATH")),
        cron_timezone=cli_timezone(environ),
        reasoning_effort=config.reasoning_effort,
        permission_mode="bypassPermissions" if bypass else "default",
        allowed_tools=_MANAGED_CLAUDE_WORK_TOOLS if approve_work_tools else (),
        new_session_id=fresh,
        local_mcp=_claude_sdk_tools(config.tools, full_access=config.harness_skip_permissions),
        system_prompt_append=REPLY_DRAFT_INSTRUCTION if live_reply else None,
    )
    if config.model is not None:
        settings = replace(settings, model=config.model)
    return ClaudeSession(
        settings, environ=explicit_claude_environ(environ), binding=SessionBinding(), clock=clock
    )


def open_owner_codex_session(
    config: OwnerHarnessConfig, clock: SessionClock, *, live_reply: bool
) -> CodexSession:
    environ = _provider_environment(config)
    _ = environ.pop(OAUTH_TOKEN_ENV, None)
    environ["CODEX_HOME"] = str(config.provider_home)
    full_access = config.harness_skip_permissions
    settings = CodexConfig(
        developer_instructions=REPLY_DRAFT_INSTRUCTION if live_reply else None,
        cwd=config.workspace,
        binary=str(config.executable),
        model=config.model,
        reasoning_effort=config.reasoning_effort,
    )
    if config.codex_workspace_tools:
        policy = CodexWorkspacePolicy(
            config.workspace,
            _codex_mcp_servers(config.provider_home),
            _codex_sdk_scope(config.tools),
            full_access=full_access,
        )
        settings = replace(
            settings,
            sandbox=policy.sandbox,
            approval_policy="never",
            approval_decision="accept" if full_access else "decline",
            workspace_policy=policy,
        )
    elif full_access:
        settings = replace(
            settings,
            sandbox="danger-full-access",
            approval_policy="never",
            approval_decision="accept",
            extra_args=("-c", 'web_search="live"'),
        )
    return CodexSession(settings, environ=environ, binding=SessionBinding(), clock=clock)


def _codex_sdk_scope(tools: OwnerToolLaunch | None) -> CodexWorkspaceSDK | None:
    if tools is None or not (
        tools.may_identify
        or tools.may_send
        or tools.may_spawn
        or tools.may_ask
        or tools.may_close_question
        or tools.peer_tools
    ):
        return None
    return CodexWorkspaceSDK(
        OWNER_MCP_SERVER_NAME,
        OWNER_MCP_MODULE,
        tuple(
            name
            for name, _ in OWNER_TOOL_SUMMARIES
            if {
                "agent_identity": tools.may_identify,
                "send_message": tools.may_send,
                OWNER_SPAWN_TOOL: tools.may_spawn,
                OWNER_ASK_TOOL: tools.may_ask,
                OWNER_CLOSE_QUESTION_TOOL: tools.may_close_question,
            }.get(name, False)
        )
        + tools.peer_tools,
        tools.python,
        tools.socket_path,
        (
            *((OWNER_SPAWN_ARGUMENT,) if tools.may_spawn else ()),
            *peer_tool_arguments(tools.peer_tools),
        ),
    )


def _codex_mcp_servers(home: Path) -> tuple[str, ...]:
    path = home / "config.toml"
    try:
        with path.open("rb") as source:
            raw = source.read(65537)
    except FileNotFoundError:
        return ()
    if len(raw) > 65536:
        raise ValueError("Codex configuration exceeds the managed profile boundary")
    settings = object_of(tomllib.loads, raw.decode())
    servers = settings.get("mcp_servers", {}) if is_object_dict(settings) else None
    if not is_object_dict(servers) or len(servers) > 64:
        raise ValueError("Codex configuration has an unbounded MCP registry")
    return tuple(sorted(servers))


def _agy(config: OwnerHarnessConfig, clock: SessionClock) -> AgySession:
    environ = _provider_environment(config)
    _ = environ.pop(OAUTH_TOKEN_ENV, None)
    environ["HOME"] = str(config.provider_home)
    settings = AntigravityConfig(
        cwd=config.workspace,
        executable=(str(config.executable),),
        skip_permissions=config.harness_skip_permissions,
        require_output_attribution=True,
    )
    if config.model is not None:
        settings = replace(
            settings, model=resolve_antigravity_cli_model(config.model, config.reasoning_effort)
        )
    return open_antigravity_session(
        settings,
        environ=environ,
        binding=SessionBinding(),
        clock=clock,
        mcp_scopes=()
        if config.tools is None
        else (*config.tools.workspace_mcp, *config.tools.owner_mcp),
    )


class OwnerAgyResident:
    def __init__(
        self,
        config: OwnerHarnessConfig,
        resume: str | None,
        clock: SessionClock,
        publish: Callable[[AgyBackgroundRecord], Awaitable[None]],
        tasks: asyncio.TaskGroup,
    ) -> None:
        self._session = _agy(config, clock)
        self._home, self._resume, self._publish = config.provider_home, resume, publish
        self._tasks = tasks
        self._wanted: asyncio.Queue[BridgeEvent] | None = None
        self._identity: str | None = None
        self._ready = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._unconfirmed_background = 0
        self._unconfirmed_isolation = False

    async def _serve(self) -> None:
        background: TurnStarted | None = None
        try:
            await self._session.start(resume=self._resume)
            self._identity = _opened_identity(self._session, self._resume)
            self._ready.set()
            async for event in self._session.events():
                if isinstance(event, SessionFailed):
                    self._unconfirmed_isolation = True
                if isinstance(event, TurnStarted) and event.origin is TurnOrigin.HARNESS:
                    background = event
                elif (
                    isinstance(event, TurnCompleted)
                    and background
                    and event.turn_id == background.turn_id
                ):
                    await self._save_background(self._identity, background, event)
                    background = None
                elif self._wanted is not None:
                    self._wanted.put_nowait(event)
        except Exception:
            logger.opt(exception=True).warning("Resident Antigravity provider stopped")
        finally:
            self._ready.set()
            if self._wanted is not None:
                self._wanted.put_nowait(
                    SessionFailed(error="Resident Antigravity provider stopped")
                )

    async def _save_background(
        self, session: str, started: TurnStarted, completed: TurnCompleted
    ) -> None:
        try:
            proof = await asyncio.to_thread(
                prove_agy_background_reply, self._home, session, started, completed
            )
            await self._publish(proof)
        except (AgyOwnerRecordError, OSError, ValueError):
            self._unconfirmed_background += 1
            logger.warning("Antigravity background outcome requires reconciliation")

    async def turn(
        self,
        input: HarnessInput,
        *,
        tools: OwnerToolLaunch | None = None,
        drafts: ProviderReplyDrafts | None = None,
        work: ProviderWorkSteps | None = None,
    ) -> OwnerHarnessOutcome:
        observed = _Observed(drafts=drafts, work=work)
        submitted = foreground_settled = False
        events: asyncio.Queue[BridgeEvent] | None = None
        registrations = ExitStack()

        def prepare(entry: HarnessInput) -> HarnessInput:
            nonlocal submitted
            if tools is not None:
                registrations.enter_context(tools.register(self._session.cli_pid))
            submitted = True
            return entry

        try:
            if self._task is None:
                self._task = self._tasks.create_task(self._serve())
            _ = await self._ready.wait()
            if self._identity is None or self._task.done():
                return OwnerHarnessOutcome(
                    "not_submitted", self._resume, "Antigravity process unavailable"
                )
            if self._isolation_unconfirmed():
                return OwnerHarnessOutcome(
                    "unknown",
                    self._identity,
                    "Antigravity writer isolation requires reconciliation",
                )
            if self._wanted is not None:
                return OwnerHarnessOutcome(
                    "unknown", self._identity, "Antigravity already has a foreground input"
                )
            events = asyncio.Queue[BridgeEvent]()
            self._wanted = events
            with registrations:
                await self._session.deliver_with_opening((input,), prepare=prepare)
                terminal = await observed.wait(
                    self._session, input.key, self._identity, events=_queued_events(events)
                )
            outcome = _outcome(terminal, self._identity, observed, agy=True)
            foreground_settled = outcome.status in ("completed", "unsealed_stop")
            return outcome
        except asyncio.CancelledError:
            if submitted:
                await _interrupt(self._session, observed.turn_id)
            raise
        except Exception as error:
            if submitted:
                await _interrupt(self._session, observed.turn_id)
            return OwnerHarnessOutcome(
                "unknown" if submitted else "not_submitted", self._identity, type(error).__name__
            )
        finally:
            if submitted and not foreground_settled:
                self._unconfirmed_isolation = True
            if events is not None:
                self._wanted = None

    def _isolation_unconfirmed(self) -> bool:
        if self._session.transport_exit_unconfirmed():
            self._unconfirmed_isolation = True
        return self._unconfirmed_isolation

    async def close(self) -> tuple[bool, int]:
        pending = len(self._session.background_work().items)
        _ = self._isolation_unconfirmed()
        try:
            await self._session.close()
        except BaseException:
            if self._task is not None:
                _ = self._task.cancel()
                _ = await asyncio.gather(self._task, return_exceptions=True)
            raise
        if self._task is not None:
            await self._task
        confirmed = self._session.close_isolated is True and not self._unconfirmed_isolation
        return confirmed, pending + self._unconfirmed_background

    def schedule_work(self) -> tuple[BackgroundItem, ...]:
        if self._task is None or self._task.done():
            return ()
        scheduled = (BackgroundKind.SCHEDULE, BackgroundKind.CRON, BackgroundKind.WAKEUP)
        return tuple(
            item for item in self._session.background_work().items if item.kind in scheduled
        )

    @property
    def has_background_work(self) -> bool:
        return bool(self._session.background_work())


async def _queued_events(events: asyncio.Queue[BridgeEvent]) -> AsyncIterator[BridgeEvent]:
    while True:
        yield await events.get()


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
    clock: SessionClock,
    draft: VisibleDraft | None = None,
    work: ProviderWorkSteps | None = None,
) -> OwnerHarnessOutcome:
    _validate_directories(config)
    if resume is not None:
        _ = _require_session_id(resume)
    drafts = None if draft is None and work is None else ProviderReplyDrafts(config.harness, draft)
    match config.harness:
        case Harness.CLAUDE_CODE:
            return await _run_claude(config, input, resume, clock, drafts=drafts, work=work)
        case Harness.CODEX:
            return await _run_session(
                open_owner_codex_session(config, clock, live_reply=draft is not None),
                input,
                resume,
                resume,
                codex_home=config.provider_home if resume is not None else None,
                tools=config.tools,
                drafts=drafts,
                work=work,
            )
        case Harness.ANTIGRAVITY:
            return await _run_session(
                _agy(config, clock),
                input,
                resume,
                resume,
                tools=config.tools,
                drafts=drafts,
                work=work,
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
    clock: SessionClock,
    *,
    drafts: ProviderReplyDrafts | None,
    work: ProviderWorkSteps | None,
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
    session = _claude(
        config, clock, fresh=expected if resume is None else None, live_reply=drafts is not None
    )
    outcome = await _run_session(
        session,
        input,
        resume,
        expected,
        tools=config.tools,
        drafts=drafts,
        work=work,
        observe_claude_rate_limit=config.observe_claude_rate_limit,
    )
    return replace(outcome, record_floor=floor)


def _outcome(
    terminal: TurnCompleted, expected: str, observed: _Observed, *, agy: bool
) -> OwnerHarnessOutcome:
    if agy:
        reason = _agy_stop_reason(terminal)
        if reason is None:
            return OwnerHarnessOutcome("unknown", expected, "Antigravity stop is unconfirmed")
        if terminal.record_projection is None:
            return OwnerHarnessOutcome("unsealed_stop", expected)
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
    *,
    codex_home: Path | None = None,
    tools: OwnerToolLaunch | None = None,
    drafts: ProviderReplyDrafts | None = None,
    work: ProviderWorkSteps | None = None,
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
) -> OwnerHarnessOutcome:
    observed = _Observed(drafts=drafts, work=work)
    submitted = False
    codex_floor = None
    outcome = OwnerHarnessOutcome("not_submitted", expected)
    registrations = ExitStack()

    def prepare(entry: HarnessInput) -> HarnessInput:
        nonlocal submitted
        if tools is not None:
            registrations.enter_context(tools.register(session.cli_pid))
        submitted = True
        return entry

    try:
        await session.start(resume=resume)
        expected = _opened_identity(session, expected)
        if codex_home is not None:
            codex_floor = await _capture_opened_codex(session, codex_home, expected)
        with registrations:
            if isinstance(session, AgySession):
                await session.deliver_with_opening((input,), prepare=prepare)
            else:
                await session.deliver((prepare(input),))
            terminal = await observed.wait(
                session, input.key, expected, observe_claude_rate_limit=observe_claude_rate_limit
            )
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
