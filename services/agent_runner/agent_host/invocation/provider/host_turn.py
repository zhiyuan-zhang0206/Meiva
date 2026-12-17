from __future__ import annotations

import asyncio
import tomllib
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractContextManager, ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal
from uuid import UUID

from base.agents.to_user.steps.render import USER_MESSAGE_STEPS_REMINDER
from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import MEIVA_HOME_ENV, NETWORK_PROXY_KEYS
from base.host.env.harness_binaries import resolve_harness_binary
from base.lm.harness import (
    BridgeEvent,
    HarnessInput,
    SessionFailed,
    TurnCompleted,
    TurnOrigin,
    TurnStarted,
)
from base.lm.harness.antigravity import AgySession, AntigravityConfig, resolve_antigravity_cli_model
from base.lm.harness.base_session import SessionBinding, SessionClock
from base.lm.harness.claude import OAUTH_TOKEN_ENV, AuthConfig, BridgeConfig
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.codex import CodexCodeAct, CodexConfig, CodexWorkspacePolicy
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.session import BackgroundItem, BackgroundWorkReporting
from base.lm.harness.wiring import cli_timezone, explicit_claude_environ, open_antigravity_session
from base.log import logger
from services.agent_runner.agent_host.invocation.host_turn_types import ExternalHarnessHandoff

from .agy_background_record import AgyBackgroundRecord, prove_agy_background_reply
from .agy_mcp_workspace import PinnedWorkspaceRead
from .agy_record import AgyHostRecordError
from .desktop_mcps import desktop_mcp_environment, desktop_mcp_scopes
from .foreground import (
    ClaudeRateLimitObserver as ClaudeRateLimitObserver,
)
from .foreground import (
    HostHarnessOutcome as HostHarnessOutcome,
)
from .foreground import (
    ObservedHostTurn,
)
from .foreground import (
    ProviderChatSteering as ProviderChatSteering,
)
from .reply_stream import REPLY_DRAFT_INSTRUCTION, ProviderReplyDrafts, VisibleDraft
from .sdk_tools import HostToolLaunch, ProcessSDKRegistration
from .work_steps import ProviderWorkSteps

# meiva:link base/lm/harness/docs/host-turn.md

HOST_HARNESS_ENV_KEYS = NETWORK_PROXY_KEYS | frozenset(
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


@dataclass(frozen=True, slots=True)
class HostHarnessConfig:
    harness: Harness
    workspace: Path
    environ: Mapping[str, str] = field(repr=False)
    executable: Path
    provider_home: Path
    model: str | None = None
    reasoning_effort: str | None = None
    sdk_disable: tuple[str, ...] = ()
    user_delivery_mode: Literal["naive", "prefix"] = "naive"
    tools: HostToolLaunch | None = None
    codex_workspace_tools: bool = False
    managed_claude_credentials: bool = False
    antigravity_workspace_reads: Mapping[str, PinnedWorkspaceRead] = field(
        default_factory=dict[str, PinnedWorkspaceRead]
    )
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None
    harness_skip_permissions: bool = False
    external_handoff: ExternalHarnessHandoff | None = None
    display_to_user: bool = True
    meiva_home: Path | None = None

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
            raise ValueError("A host harness must be an external harness")
        if self.antigravity_workspace_reads and self.harness is not Harness.ANTIGRAVITY:
            raise ValueError("Workspace MCP reads require Antigravity")
        if self.codex_workspace_tools and self.harness is not Harness.CODEX:
            raise ValueError("Managed Codex workspace tools require Codex")
        if self.observe_claude_rate_limit is not None and self.harness is not Harness.CLAUDE_CODE:
            raise ValueError("Claude rate limit observation requires Claude Code")
        for path in (self.workspace, self.executable, self.provider_home):
            if not path.is_absolute():
                raise ValueError("Host harness paths must be absolute")
        if not Path(self.environ.get("HOME", "")).is_absolute():
            raise ValueError("Host harness requires an explicit absolute HOME")


def _require_session_id(value: str) -> str:
    if str(UUID(value)) != value:
        raise ValueError("Host harness requires a canonical provider session UUID")
    return value


# meiva:note
# A provider CLI's own `meiva` processes (the SDK it runs from its shell) resolve the host home
# the host names here, never the `~/.meiva` that the provider's HOME would imply: the launch spec
# carries the home, as it carries the SDK socket.
# meiva:link docs/decisions/runtime/hosts/2026-12-18-host-config-topology.md
def _provider_environment(config: HostHarnessConfig) -> dict[str, str]:
    environ = {key: value for key, value in config.environ.items() if key in HOST_HARNESS_ENV_KEYS}
    if config.tools is not None:
        if config.meiva_home is None:
            raise ValueError("A host harness with Meiva SDK tools requires the host home")
        environ.update(config.tools.environment())
        environ[MEIVA_HOME_ENV] = str(config.meiva_home)
    socket_path = None if config.tools is None else config.tools.socket_path
    environ.update(desktop_mcp_environment(socket_path, config.environ))
    return environ


def provider_instructions(
    tools: HostToolLaunch | None,
    *,
    live_reply: bool = False,
    display_to_user: bool = True,
) -> str | None:
    parts = [REPLY_DRAFT_INSTRUCTION] if live_reply else []
    if tools is not None and tools.enabled:
        show_steps = tools.may_set_steps and display_to_user
        examples = (
            (tools.may_identify, "print(meiva.self.AGENT_ID)"),
            ("list_agents" in tools.peer_tools, "print(meiva.agents.list_agents(limit=20))"),
            ("get_status" in tools.peer_tools, "meiva.agents.get_status(agent_id)"),
            ("get_last_message" in tools.peer_tools, "meiva.agents.get_last_message(agent_id)"),
            (
                "interrupt" in tools.peer_tools,
                'meiva.agents.interrupt(agent_id, "reason", operation_key=key)',
            ),
            (tools.may_send, 'meiva.agents.send_message(agent_id, "update", operation_key=key)'),
            (
                tools.may_spawn,
                'meiva.agents.spawn("task", config_overlay={"llm_model": model}, operation_key=key)',
            ),
            (tools.may_ask, 'meiva.ui.ask([{"title": "Which option?"}], operation_key=key)'),
            (tools.may_close_question, "meiva.ui.close_question(question_id)"),
            (
                show_steps,
                'meiva.ui.set_steps([{"title": "Phase 1", "status": "in_progress"}])',
            ),
        )
        methods = "\n".join(f"- `{example}`" for enabled, example in examples if enabled)
        parts.append(
            "Meiva Python SDK (CodeAct)\n"
            "Meiva capabilities are not exposed as MCP tools. From your shell/command tool, run "
            + """`"$MEIVA_PYTHON" -c 'import meiva; meiva.help()'`. """
            + "Use the same pattern for the enabled calls below. Supply your own arguments "
            "and reuse the operation key when retrying the same action.\n" + methods
        )
        if show_steps:
            parts.append(USER_MESSAGE_STEPS_REMINDER)
    return "\n\n".join(parts) or None


def _agy_sdk_input(
    entry: HarnessInput, tools: HostToolLaunch | None, *, display_to_user: bool = True
) -> HarnessInput:
    instructions = provider_instructions(tools, display_to_user=display_to_user)
    if instructions is None:
        return entry
    return entry.with_lead_text(lambda text: f"{instructions}\n\n{text}")


def open_host_claude_session(
    config: HostHarnessConfig, clock: SessionClock, *, fresh: str | None, live_reply: bool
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
        local_mcp=None,
        system_prompt_append=provider_instructions(
            config.tools, live_reply=live_reply, display_to_user=config.display_to_user
        ),
    )
    if config.model is not None:
        settings = replace(settings, model=config.model)
    return ClaudeSession(
        settings, environ=explicit_claude_environ(environ), binding=SessionBinding(), clock=clock
    )


def open_host_codex_session(
    config: HostHarnessConfig, clock: SessionClock, *, live_reply: bool
) -> CodexSession:
    environ = _provider_environment(config)
    _ = environ.pop(OAUTH_TOKEN_ENV, None)
    environ["CODEX_HOME"] = str(config.provider_home)
    full_access = config.harness_skip_permissions
    settings = CodexConfig(
        developer_instructions=provider_instructions(
            config.tools, live_reply=live_reply, display_to_user=config.display_to_user
        ),
        cwd=config.workspace,
        binary=str(config.executable),
        model=config.model,
        reasoning_effort=config.reasoning_effort,
    )
    if config.codex_workspace_tools:
        policy = CodexWorkspacePolicy(
            config.workspace,
            _codex_mcp_servers(config.provider_home),
            codeact=_codex_codeact(config.tools),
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


def _codex_codeact(tools: HostToolLaunch | None) -> CodexCodeAct | None:
    if tools is None or not tools.enabled:
        return None
    runtime = tools.python.parent.parent
    roots = {runtime.resolve(), tools.python.resolve().parent.parent}
    venv_config = runtime / "pyvenv.cfg"
    try:
        lines = venv_config.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for line in lines:
        key, _, value = line.partition("=")
        if key.strip() == "home":
            home = Path(value.strip())
            if home.is_absolute():
                base = home.parent
                roots.add(base.resolve())
                if base.is_symlink():
                    roots.add(base.parent.resolve())
            break
    environment = tools.environment()
    checkout = Path(environment["MEIVA_PYTHON"]).parents[4]
    return CodexCodeAct(environment, (checkout, *sorted(roots)), tools.socket_path)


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


def _agy(config: HostHarnessConfig, clock: SessionClock) -> AgySession:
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
    workspace_scopes = (
        config.tools.workspace_mcp
        if config.tools is not None and config.antigravity_workspace_reads
        else ()
    )
    desktop_scopes = desktop_mcp_scopes(
        python=None if config.tools is None else config.tools.python,
        socket_path=None if config.tools is None else config.tools.socket_path,
        environ=environ,
    )
    return open_antigravity_session(
        settings,
        environ=environ,
        binding=SessionBinding(),
        clock=clock,
        mcp_scopes=(*workspace_scopes, *desktop_scopes),
    )


class HostAgyResident:
    def __init__(
        self,
        config: HostHarnessConfig,
        resume: str | None,
        clock: SessionClock,
        publish: Callable[[AgyBackgroundRecord], Awaitable[None]],
        tasks: asyncio.TaskGroup,
    ) -> None:
        self._session = _agy(config, clock)
        self._home, self._resume, self._publish = config.provider_home, resume, publish
        self._display_to_user = config.display_to_user
        self._tasks = tasks
        self._wanted: asyncio.Queue[BridgeEvent] | None = None
        self._identity: str | None = None
        self._ready = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._unconfirmed_background = 0
        self._unconfirmed_isolation = False
        self._registration = ProcessSDKRegistration()
        self._submitted = False
        # Set by an in-band interrupt the CLI confirmed: the turn settles interrupted and the
        # process keeps its background work.
        self._interrupted: str | None = None

    async def _serve(self) -> None:
        background: TurnStarted | None = None
        try:
            await self._session.start(resume=self._resume)
            self._identity = opened_identity(self._session, self._resume)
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
        except (AgyHostRecordError, OSError, ValueError):
            self._unconfirmed_background += 1
            logger.warning("Antigravity background outcome requires reconciliation")

    async def turn(
        self,
        input: HarnessInput,
        *,
        tools: HostToolLaunch | None = None,
        drafts: ProviderReplyDrafts | None = None,
        work: ProviderWorkSteps | None = None,
        steering: ProviderChatSteering | None = None,
    ) -> HostHarnessOutcome:
        observed = ObservedHostTurn(drafts=drafts, work=work, steering=steering)
        submitted = foreground_settled = False
        events: asyncio.Queue[BridgeEvent] | None = None

        def prepare(entry: HarnessInput) -> HarnessInput:
            nonlocal submitted
            self._registration.follow(tools, self._session.cli_pid)
            submitted = self._submitted = True
            return _agy_sdk_input(entry, tools, display_to_user=self._display_to_user)

        try:
            _ = await self.open()
            identity = self._admitting()
            if isinstance(identity, HostHarnessOutcome):
                return identity
            events = asyncio.Queue[BridgeEvent]()
            self._wanted, self._submitted, self._interrupted = events, False, None
            await self._session.deliver_with_opening((input,), prepare=prepare)
            outcome = await observed.wait(
                self._session, input.key, identity, events=queued_events(events)
            )
            if self._interrupted is not None and outcome.status != "completed":
                outcome = replace(outcome, status="interrupted", detail=self._interrupted)
            foreground_settled = outcome.status in ("completed", "unsealed_stop", "interrupted")
            return outcome
        except asyncio.CancelledError:
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            raise
        except Exception as error:
            if submitted:
                await interrupt_provider_turn(self._session, observed.turn_id)
            return HostHarnessOutcome(
                "unknown" if submitted else "not_submitted", self._identity, type(error).__name__
            )
        finally:
            if submitted and not foreground_settled:
                self._unconfirmed_isolation = True
            if events is not None:
                self._wanted = None

    def _admitting(self) -> str | HostHarnessOutcome:
        """The session that takes the next input, or why the open process takes none now."""
        if self._identity is None or self._task is None or self._task.done():
            return HostHarnessOutcome(
                "not_submitted", self._resume, "Antigravity process unavailable"
            )
        if self._isolation_unconfirmed():
            return HostHarnessOutcome(
                "not_submitted",
                self._identity,
                "Antigravity writer isolation requires a fresh provider",
            )
        if self._wanted is not None:
            return HostHarnessOutcome(
                "not_submitted", self._identity, "Antigravity already has a foreground input"
            )
        return self._identity

    @property
    def in_turn(self) -> bool:
        return self._wanted is not None

    @property
    def submitted(self) -> bool:
        """The input of the turn now running, or of the last one, reached the process."""
        return self._submitted

    @property
    def interruptible(self) -> bool:
        return (
            self._wanted is not None
            and self._submitted
            and self._task is not None
            and not self._task.done()
        )

    # meiva:note
    # The in-band interrupt: ACP `session/cancel`. Its `cancelled` result confirms the interrupt,
    # ends the turn's foreground tools and keeps the process, with its timers and detached tasks,
    # for the next prompt (recorded in the Antigravity bridge docs). Only a confirmed cancel
    # settles the turn interrupted; False leaves the caller to close the process.
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    async def interrupt(self, seconds: float) -> bool:
        self._interrupted = "The turn was interrupted in the agent's Antigravity process"
        try:
            async with asyncio.timeout(seconds):
                report = await self._session.interrupt()
        except Exception as error:
            logger.opt(exception=error).warning("Antigravity did not settle the interrupt")
            report = None
        if report is None or report.turn_id is None or report.settled is False:
            self._unconfirmed_isolation = True
            return False
        return True

    def interrupt_closes(self, detail: str) -> None:
        """The interrupt fell back to closing the process: the turn says so when it ends."""
        self._interrupted = detail

    async def open(self) -> int | None:  # the CLI pid, recorded before any input is submitted
        if self._task is None:
            self._task = self._tasks.create_task(self._serve())
        _ = await self._ready.wait()
        return self._session.cli_pid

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
        finally:
            self._registration.close()
        if self._task is not None:
            await self._task
        confirmed = self._session.close_isolated is True and not self._unconfirmed_isolation
        return confirmed, pending + self._unconfirmed_background

    def schedule_work(self) -> tuple[BackgroundItem, ...]:
        if self._task is None or self._task.done():
            return ()
        return self._session.background_work().items

    def open_work(self) -> tuple[BackgroundItem, ...]:
        """What the process still runs, read in any state: closing it now would stop this."""
        return self._session.background_work().items

    @property
    def has_background_work(self) -> bool:
        return bool(self._session.background_work())


async def queued_events(events: asyncio.Queue[BridgeEvent]) -> AsyncIterator[BridgeEvent]:
    while True:
        yield await events.get()


async def interrupt_provider_turn(session: _Session, turn_id: str | None) -> None:
    try:
        async with asyncio.timeout(session.config.cancel_settle_seconds):
            _ = await session.interrupt(turn_id=turn_id)
    except Exception as error:
        logger.opt(exception=error).warning("Host harness interrupt did not settle")


async def run_host_turn(
    config: HostHarnessConfig,
    input: HarnessInput,
    *,
    resume: str | None,
    clock: SessionClock,
    draft: VisibleDraft | None = None,
    work: ProviderWorkSteps | None = None,
    steering: ProviderChatSteering | None = None,
    on_session: Callable[[BackgroundWorkReporting], AbstractContextManager[None]] | None = None,
) -> HostHarnessOutcome:
    """Run one turn in a provider process opened for it; Claude and Codex turns go to residents."""
    validate_directories(config)
    if resume is not None:
        _ = _require_session_id(resume)
    drafts = None if draft is None and work is None else ProviderReplyDrafts(config.harness, draft)
    match config.harness:
        case Harness.CLAUDE_CODE | Harness.CODEX:
            raise ValueError(f"A {config.harness} turn runs in the agent's resident CLI")
        case Harness.ANTIGRAVITY:
            return await _run_session(
                _agy(config, clock),
                input,
                resume,
                resume,
                tools=config.tools,
                drafts=drafts,
                work=work,
                steering=steering,
                on_session=on_session,
                display_to_user=config.display_to_user,
            )
        case _:
            return HostHarnessOutcome("not_submitted", resume, "unsupported host harness")


def validate_directories(config: HostHarnessConfig) -> None:
    if config.workspace.resolve(strict=True) != config.workspace or not config.workspace.is_dir():
        raise ValueError("Host harness workspace must be an existing canonical directory")
    if not config.provider_home.is_dir():
        raise ValueError("Host harness provider home must be an existing directory")


async def _run_session(
    session: _Session,
    input: HarnessInput,
    resume: str | None,
    expected: str | None,
    *,
    tools: HostToolLaunch | None = None,
    drafts: ProviderReplyDrafts | None = None,
    work: ProviderWorkSteps | None = None,
    observe_claude_rate_limit: ClaudeRateLimitObserver | None = None,
    steering: ProviderChatSteering | None = None,
    on_session: Callable[[BackgroundWorkReporting], AbstractContextManager[None]] | None = None,
    display_to_user: bool = True,
) -> HostHarnessOutcome:
    observed = ObservedHostTurn(drafts=drafts, work=work, steering=steering)
    submitted = False
    outcome = HostHarnessOutcome("not_submitted", expected)
    registration = ProcessSDKRegistration()

    def prepare(entry: HarnessInput) -> HarnessInput:
        nonlocal submitted
        registration.follow(tools, session.cli_pid)
        submitted = True
        return (
            _agy_sdk_input(entry, tools, display_to_user=display_to_user)
            if isinstance(session, AgySession)
            else entry
        )

    try:
        await session.start(resume=resume)
        expected = opened_identity(session, expected)
        with ExitStack() as tracking:
            if on_session is not None:
                _ = tracking.enter_context(on_session(session))
            if isinstance(session, AgySession):
                await session.deliver_with_opening((input,), prepare=prepare)
            else:
                await session.deliver((prepare(input),))
            outcome = await observed.wait(
                session, input.key, expected, observe_claude_rate_limit=observe_claude_rate_limit
            )
    except asyncio.CancelledError:
        if submitted:
            await interrupt_provider_turn(session, observed.turn_id)
        raise
    except Exception as error:
        if submitted:
            await interrupt_provider_turn(session, observed.turn_id)
        outcome = HostHarnessOutcome(
            "unknown" if submitted else "not_submitted", expected, type(error).__name__
        )
    finally:
        outcome = await _release_session(
            session,
            outcome,
            expected,
            registration,
            submitted=submitted,
        )
    return outcome


async def _release_session(
    session: _Session,
    outcome: HostHarnessOutcome,
    expected: str | None,
    registration: ProcessSDKRegistration,
    *,
    submitted: bool,
) -> HostHarnessOutcome:
    try:
        await session.close()
    except Exception as error:
        logger.opt(exception=error).warning("Host harness shutdown failed")
        outcome = HostHarnessOutcome("unknown", expected, "provider shutdown failed")
    finally:
        registration.close()
    if submitted and session.close_isolated is not True:
        return HostHarnessOutcome("unknown", expected, "provider process isolation unconfirmed")
    return outcome


def opened_identity(session: _Session, expected: str | None) -> str:
    opened = session.session_id
    if opened is not None:
        if expected is not None and opened != expected:
            raise RuntimeError("Provider opened a different session")
        return _require_session_id(opened)
    if isinstance(session, ClaudeSession) and expected is not None:
        return expected
    raise RuntimeError("Provider did not open a session")
