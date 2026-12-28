from __future__ import annotations

import asyncio
import contextlib
import hashlib
from collections.abc import AsyncIterator, Awaitable, Mapping
from dataclasses import replace
from pathlib import Path

import httpx

from base.api_contracts.harness.arp.events import (
    ContextUsage,
    SessionFailed,
    StreamEnd,
    StreamEndReason,
)
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.harness_binaries import resolve_harness_binary
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import with_launch_facts
from base.lm.harness.antigravity.config import (
    MINIMUM_ACP_VERSION,
    AntigravityConfig,
    require_fork_support,
    require_steering_version,
)
from base.lm.harness.antigravity.mcp_mounts import unmounted_servers
from base.lm.harness.antigravity.rpc import (
    LIVE_SUBMIT_TIMEOUT_SECONDS,
    AntigravityServer,
    find_process_rpc_server,
    read_descendant_snapshot,
    read_trajectory,
    read_trajectory_steps,
)
from base.lm.harness.antigravity.trajectory import DescendantSnapshot, Trajectory
from base.lm.harness.antigravity.wire.acp import PromptCapabilities, prompt_blocks
from base.lm.harness.cancel import CancelReport, Sweep, observed_cancel
from base.lm.harness.delivery import HarnessInput
from base.lm.harness.process import ChildProbe, WaitClock, wait_gone
from base.lm.harness.session.acp.transport import (
    MAX_FRAME_BYTES,
    AcpRequestError,
    AcpTransport,
    StdioMcpToolScope,
    StreamEndError,
)
from base.lm.harness.session.acp.transport import (
    TransportClosedError as TransportClosedError,
)
from base.lm.harness.session.failure import HarnessConfigurationError
from base.lm.harness.session.mcp_server import StdioMcpServer
from base.log import logger
from base.native_process.process_control import SYSTEM_PROCESS_CONTROL, ProcessControl

CANCEL_POLL_SECONDS = 0.02
# JSON-RPC 2.0 "Invalid params": the CLI's answer when `session/set_model` names a model ID
# outside its catalogue (`Unknown model ID: <id>`).
_JSONRPC_INVALID_PARAMS = -32602
# ACP "resource not found": the CLI's answer when `session/load` names a session it does not hold
# (`Session not found: <id>`).
_ACP_RESOURCE_NOT_FOUND = -32002


def _permission_outcome(params: dict[str, object]) -> dict[str, object]:
    options = params.get("options")
    if is_object_list(options):
        for kind in ("reject_once", "reject_always"):
            for option in options:
                if is_object_dict(option) and option.get("kind") == kind:
                    option_id = option.get("optionId")
                    if isinstance(option_id, str):
                        return {"outcome": {"outcome": "selected", "optionId": option_id}}
    return {"outcome": {"outcome": "cancelled"}}


# meiva:note
# Antigravity's ACP `usage_update` reports the CLI's own context occupancy (`used`) and
# window size (`size`). A malformed update says nothing rather than guessing a number.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
def context_usage_from(
    update: Mapping[str, object], *, turn_id: str | None = None
) -> ContextUsage | None:
    if update.get("sessionUpdate") != "usage_update":
        return None
    used = update.get("used")
    if type(used) is not int or used < 0:
        return None
    size = update.get("size")
    window = size if type(size) is int and size > 0 else None
    return ContextUsage(used_tokens=used, window_tokens=window, turn_id=turn_id)


class AgyTransport:
    def __init__(
        self,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str],
        owner_uid: int,
        generation_id: str,
        clock: WaitClock,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        mcp_scopes: tuple[StdioMcpToolScope, ...] = (),
        process_control: ProcessControl = SYSTEM_PROCESS_CONTROL,
    ) -> None:
        if not generation_id:
            raise ValueError("an ACP transport requires a process generation ID")
        self._config = config
        self._clock = clock
        self._mcp_scopes = mcp_scopes
        self._prompt_capabilities = PromptCapabilities()
        self._initialized: dict[str, object] | None = None
        self._environ = dict(environ)
        self._process_marker = ("MEIVA_AGY_GEN_ID", generation_id)
        self._csrf_token = (
            self._environ.get("ANTIGRAVITY_SERVER_CSRF_TOKEN", "").strip()
            or hashlib.sha256(str(config.cwd).encode("utf-8")).hexdigest()[:32]
        )
        self._environ = with_launch_facts(
            ProcessKind.EXTERNAL_CLI,
            self._environ,
            {
                "ANTIGRAVITY_SERVER_CSRF_TOKEN": self._csrf_token,
                self._process_marker[0]: self._process_marker[1],
            },
            harness="antigravity",
        )
        self.acp = AcpTransport(
            cwd=config.cwd,
            environ=self._environ,
            owner_uid=owner_uid,
            process_marker=self._process_marker,
            settle_seconds=config.cancel_settle_seconds,
            request_seconds=config.startup_request_seconds,
            executable_label="agy",
            max_frame_bytes=max_frame_bytes,
            oom_score_adj=config.oom_score_adj,
            process_control=process_control,
        )
        self._close_lock = asyncio.Lock()
        self._closing = False
        self._agent_id: int | None = None
        self._spawn_ms = 0.0
        self._rpc_server: AntigravityServer | None = None
        self._rpc_client: httpx.AsyncClient | None = None
        self._descendant_cache: tuple[str, float, DescendantSnapshot] | None = None
        self._descendant_lock = asyncio.Lock()

    @classmethod
    def create(
        cls,
        config: AntigravityConfig,
        *,
        environ: Mapping[str, str],
        owner_uid: int,
        generation_id: str,
        clock: WaitClock,
        mcp_scopes: tuple[StdioMcpToolScope, ...] = (),
    ) -> AgyTransport:
        home_raw = environ.get("HOME")
        resolved = resolve_harness_binary(
            config.executable[0],
            home=Path(home_raw) if home_raw else None,
            path_env=environ.get("PATH"),
        )
        config = replace(config, executable=(resolved, *config.executable[1:]))
        return cls(
            config,
            environ=environ,
            owner_uid=owner_uid,
            generation_id=generation_id,
            clock=clock,
            mcp_scopes=mcp_scopes,
        )

    @property
    def pid(self) -> int | None:
        return self.acp.pid

    @property
    def alive(self) -> bool:
        return self.acp.alive

    @property
    def returncode(self) -> int | None:
        return self.acp.returncode

    @property
    def conversation_id(self) -> str | None:
        return self.acp.conversation_id

    @property
    def stdout_ended(self) -> bool:
        return self.acp.stdout_ended

    @property
    def close_isolated(self) -> bool | None:
        return self.acp.close_isolated

    def stream_error(self, error: BaseException) -> StreamEndError:
        """`error`, with the exit code and the last stderr lines when the CLI is gone."""
        code = self.returncode
        detail = str(error) or type(error).__name__
        if isinstance(error, StreamEndError):
            end = error.stream_end
        elif code is None:
            end = StreamEnd(StreamEndReason.PROTOCOL_ERROR)
        else:
            end = StreamEnd(StreamEndReason.PROCESS_ERROR)
            detail = f"{detail} (process exit code: {code})"
        stderr = self.acp.stderr_tail if code is not None else ()
        return StreamEndError(replace(end, exit_code=code), "\n".join((detail, *stderr)))

    def stream_failure(self, error: StreamEndError, *, generation: int) -> SessionFailed:
        return SessionFailed(str(error), replace(error.stream_end, generation=generation))

    async def start(self, *, agent_id: int | None = None) -> None:
        started = self._clock.monotonic()
        self._agent_id = agent_id
        await self.acp.start(
            self._config.command(),
            secrets=(self._csrf_token,),
            on_stderr=self._log_stderr,
        )
        self._spawn_ms = (self._clock.monotonic() - started) * 1000

    def _log_stderr(self, text: str) -> None:
        logger.info("antigravity stderr: {}", text, agent_id=self._log_agent, harness="antigravity")

    @property
    def _log_agent(self) -> int | str:
        return self._agent_id if self._agent_id is not None else "-"

    def prompt_input(self, item: HarnessInput) -> list[dict[str, object]]:
        """The input as the CLI takes it; a `ValueError` when it cannot take it at all."""
        capabilities = self._prompt_capabilities
        return prompt_blocks(capabilities.negotiate(item.blocks), capabilities=capabilities)

    async def initialize(self) -> dict[str, object]:
        if self._initialized is not None:
            return self._initialized
        initialized = await self._setup("initialize", self.acp.initialize())
        require_steering_version(initialized)
        self._prompt_capabilities = PromptCapabilities.from_initialize(initialized)
        self._initialized = initialized
        return initialized

    def _session_setup(self, mcp_servers: tuple[StdioMcpServer, ...]) -> tuple[StdioMcpServer, ...]:
        scopes = self._mcp_scopes
        if scopes:
            if mcp_servers:
                raise ValueError("An Antigravity MCP tool scope owns the session server list")
            # Keep client-configured MCP servers on `agy acp`'s default lazy loading via
            # `call_mcp_tool` (1.5.26+) rather than forcing every tool schema into the prompt.
            return tuple(dict.fromkeys(scope.server for scope in scopes))
        return mcp_servers

    def _log_startup(
        self,
        opening: float,
        initialized_at: float,
        opened_at: float,
        configured_at: float,
        *,
        resumed: bool,
    ) -> None:
        logger.info(
            "Antigravity ACP startup completed",
            event="agy_acp_startup",
            agent_id=self._log_agent,
            harness="antigravity",
            resumed=resumed,
            spawn_ms=self._spawn_ms,
            initialize_ms=(initialized_at - opening) * 1000,
            open_session_ms=(opened_at - initialized_at) * 1000,
            set_model_ms=(configured_at - opened_at) * 1000,
            total_ms=self._spawn_ms + (configured_at - opening) * 1000,
        )

    def require_fork(self) -> str:
        if self._initialized is None:
            raise RuntimeError("agy ACP initialize has not completed")
        return require_fork_support(self._initialized)

    async def open_session(
        self, *, resume: str | None, mcp_servers: tuple[StdioMcpServer, ...] = ()
    ) -> str:
        opening = self._clock.monotonic()
        _ = await self.initialize()
        initialized_at = self._clock.monotonic()
        mcp_servers = self._session_setup(mcp_servers)
        try:
            session_id = await self._setup(
                "session/load" if resume else "session/new",
                self.acp.open_session(resume=resume, mcp_servers=mcp_servers),
            )
        except AcpRequestError as exc:
            if resume is None or exc.code != _ACP_RESOURCE_NOT_FOUND:
                raise
            raise HarnessConfigurationError(f"agy cannot resume the session: {exc}") from exc
        opened_at = self._clock.monotonic()
        await self._set_model(session_id)
        configured_at = self._clock.monotonic()
        self._log_startup(
            opening, initialized_at, opened_at, configured_at, resumed=resume is not None
        )
        await self._warn_unmounted(session_id, mcp_servers)
        return session_id

    async def fork_session(
        self, *, source: str, mcp_servers: tuple[StdioMcpServer, ...] = ()
    ) -> str:
        opening = self._clock.monotonic()
        _ = await self.initialize()
        _ = self.require_fork()
        initialized_at = self._clock.monotonic()
        mcp_servers = self._session_setup(mcp_servers)
        try:
            session_id = await self._setup(
                "session/fork", self.acp.fork_session(source=source, mcp_servers=mcp_servers)
            )
        except AcpRequestError as exc:
            if exc.code != _ACP_RESOURCE_NOT_FOUND:
                raise
            raise HarnessConfigurationError(f"agy cannot fork the session: {exc}") from exc
        opened_at = self._clock.monotonic()
        await self._set_model(session_id)
        configured_at = self._clock.monotonic()
        self._log_startup(opening, initialized_at, opened_at, configured_at, resumed=True)
        await self._warn_unmounted(session_id, mcp_servers)
        return session_id

    async def _set_model(self, session_id: str) -> None:
        try:
            _ = await self._setup(
                "session/set_model",
                self.acp.request(
                    "session/set_model", {"sessionId": session_id, "modelId": self._config.model}
                ),
            )
        except AcpRequestError as exc:
            if exc.code != _JSONRPC_INVALID_PARAMS:
                raise
            raise HarnessConfigurationError(
                f"agy refused model {self._config.model!r}: {exc}"
            ) from exc

    async def _setup[T](self, method: str, request: Awaitable[T]) -> T:
        """The answer to a setup request, or an error that says why the CLI gave none."""
        try:
            return await request
        except TimeoutError as exc:
            detail = f"no answer in {self._config.startup_request_seconds:g} s"
            raise self._startup_error(method, detail) from exc
        except (TransportClosedError, OSError) as exc:
            await self.acp.wait_for_exit()
            raise self._startup_error(method, str(exc)) from exc

    def _startup_error(self, method: str, detail: str) -> TransportClosedError:
        minimum = ".".join(map(str, MINIMUM_ACP_VERSION))
        cause = f"agy ACP {method} failed (requires agy {minimum} or later, exit={self.returncode})"
        return TransportClosedError("\n".join((f"{cause}: {detail}", *self.acp.stderr_tail)))

    async def _warn_unmounted(self, session_id: str, servers: tuple[StdioMcpServer, ...]) -> None:
        if not servers or (pid := self.pid) is None:
            return
        for name in await asyncio.to_thread(unmounted_servers, pid, servers):
            logger.warning(
                "Antigravity CLI did not mount the configured MCP server {}",
                name,
                event="agy_mcp_server_unmounted",
                server=name,
                agent_id=self._log_agent,
                session_id=session_id,
            )

    def cancel(self) -> None:
        self.acp.cancel()

    # meiva:note
    # Ask the running CLI to compact the active conversation through an ACP prompt whose text
    # is the CLI's `/compact` slash command. Returns the registered ACP request id for the session;
    # the session awaits both the ACP response and the new CHECKPOINT transcript row.
    # meiva:link base/lm/harness/antigravity/docs/antigravity.md
    def compact(self) -> int:
        request = self.acp.next_request_id()
        self.acp.prompt(request, [{"type": "text", "text": "/compact"}], before_write=lambda: None)
        return request

    async def report_cancel(
        self,
        probe: ChildProbe,
        observed: Mapping[int, str],
        spawned: Mapping[int, str],
        *,
        turn_id: str,
        interrupt_ms: float,
        pid: int,
    ) -> CancelReport:
        gone, waited_ms = await wait_gone(
            probe,
            spawned,
            timeout_seconds=self._config.cancel_settle_seconds,
            poll_seconds=CANCEL_POLL_SECONDS,
            clock=self._clock,
        )
        return observed_cancel(
            turn_id=turn_id,
            interrupt_ms=interrupt_ms,
            pid=pid,
            cli_alive=self.alive,
            sweep=Sweep(
                observed,
                spawned,
                gone,
                waited_ms,
                tuple(child for child in spawned if probe.is_alive(child)),
            ),
        )

    # meiva:note
    # The CLI can end before a request it sent is answered. Its stream end says why it ended, so an
    # answer that finds nobody is dropped instead of being reported in place of that reason.
    def _answer(self, request_id: int | str, result: dict[str, object]) -> None:
        with contextlib.suppress(TransportClosedError):
            self.acp.respond(request_id, result)

    def refuse_request(self, request_id: int | str) -> None:
        with contextlib.suppress(TransportClosedError):
            self.acp.respond_error(request_id)

    def reject_permission(self, request_id: int | str, params: dict[str, object]) -> None:
        self._answer(request_id, _permission_outcome(params))

    def grant_scoped_permission(self, request_id: int | str, params: dict[str, object]) -> bool:
        session, pid = self.conversation_id, self.pid
        if session is None or pid is None:
            return False
        for scope in self._mcp_scopes:
            option = scope.option(params, session)
            if option is not None and scope.authorize(pid, session):
                self._answer(request_id, {"outcome": {"outcome": "selected", "optionId": option}})
                return True
        return False

    async def flush_prompt(self) -> None:
        async with asyncio.timeout(self._config.prompt_write_seconds):
            await self.acp.flush()

    def _http_client(self) -> httpx.AsyncClient:
        if self._closing:
            raise TransportClosedError("agy is not running")
        if self._rpc_client is None:
            self._rpc_client = httpx.AsyncClient(trust_env=False)
        return self._rpc_client

    # meiva:note
    # The live state of the conversation: `GetCascadeTrajectory` exposes both the top-level run status
    # and child-step statuses while stdout is silent. An unexpected shape raises `AgyInterfaceError`.
    async def trajectory(self, *, conversation_id: str | None = None) -> Trajectory:
        server, target_conversation = await self._rpc_target(conversation_id)
        return await read_trajectory(server, target_conversation, client=self._http_client())

    async def run_error(self, *, step_offset: int) -> str | None:
        """Why a run ended whose transcript lacks the step at `step_offset`, when an error ended it.

        A model reply among these steps means that the run went on after an error it retried, or
        that it was answered and the error is a later background run's."""
        server, conversation = await self._rpc_target(None)
        steps = await read_trajectory_steps(
            server, conversation, step_offset=step_offset, client=self._http_client()
        )
        if (
            not steps
            or steps[-1].kind != "CORTEX_STEP_TYPE_ERROR_MESSAGE"
            or any(step.kind == "CORTEX_STEP_TYPE_PLANNER_RESPONSE" for step in steps)
        ):
            return None
        return steps[-1].error or "Antigravity ended the turn with an error and gave no reason."

    def _cached_descendant(self, target: str, max_age: float) -> DescendantSnapshot | None:
        if max_age <= 0.0 or self._descendant_cache is None:
            return None
        cached_parent, cached_at, cached_snap = self._descendant_cache
        if cached_parent == target and (self._clock.monotonic() - cached_at) < max_age:
            return cached_snap
        return None

    async def descendant_snapshot(
        self, *, conversation_id: str | None = None, max_age: float = 0.0
    ) -> DescendantSnapshot:
        target = conversation_id or self.conversation_id
        if target and (cached := self._cached_descendant(target, max_age)) is not None:
            return cached
        async with self._descendant_lock:
            target = conversation_id or self.conversation_id
            if target and (cached := self._cached_descendant(target, max_age)) is not None:
                return cached
            server, resolved = await self._rpc_target(conversation_id)
            snap = await read_descendant_snapshot(
                server,
                resolved,
                timeout=self._config.descendant_rpc_timeout_seconds,
                client=self._http_client(),
            )
            self._descendant_cache = (resolved, self._clock.monotonic(), snap)
            return snap

    async def _rpc_target(self, conversation_id: str | None) -> tuple[AntigravityServer, str]:
        pid = self.pid
        target_conversation = conversation_id or self.conversation_id
        if pid is None or not self.alive or not target_conversation:
            raise TransportClosedError("agy is not running")
        server = self._rpc_server
        if server is None:
            server = await self._discover_rpc_server(pid)
            self._rpc_server = server
        return server, target_conversation

    async def _discover_rpc_server(self, pid: int) -> AntigravityServer:
        try:
            async with asyncio.timeout(LIVE_SUBMIT_TIMEOUT_SECONDS):
                while self.alive and not self._closing:
                    server = await find_process_rpc_server(pid, self._csrf_token)
                    if server is not None:
                        return server
                    await asyncio.sleep(CANCEL_POLL_SECONDS)
        except TimeoutError as exc:
            raise RuntimeError(
                f"No Antigravity Connect RPC endpoint responded for process {pid}"
            ) from exc
        raise TransportClosedError("agy is not running")

    def observe_children(self) -> None:
        self.acp.observe_children()

    async def close(self, *, broken: bool = False) -> None:
        async with self._close_lock:
            self._closing = True
            try:
                await self.acp.close(broken=broken)
            finally:
                client, self._rpc_client = self._rpc_client, None
                if client is not None:
                    await client.aclose()
                self._rpc_server = None
                self._descendant_cache = None

    def events(self) -> AsyncIterator[dict[str, object]]:
        return self.acp.events()

    async def stream_end(self) -> StreamEndError:
        error = await self.acp.stream_end()
        if self.stdout_ended and not self.alive:
            # What the CLI wrote to stderr before it ended is part of the reason.
            await self.acp.wait_for_exit()
        return error
