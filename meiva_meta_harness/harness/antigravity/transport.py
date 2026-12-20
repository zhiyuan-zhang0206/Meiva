from __future__ import annotations

import asyncio
import hashlib
import re
from collections.abc import AsyncIterator, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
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
from base.log import logger
from meiva_meta_harness.harness.antigravity.config import (
    MINIMUM_ACP_VERSION,
    AntigravityConfig,
    require_steering_version,
)
from meiva_meta_harness.harness.antigravity.rpc import (
    LIVE_SUBMIT_TIMEOUT_SECONDS,
    AntigravityServer,
    find_process_rpc_server,
    read_descendant_snapshot,
    read_trajectory,
)
from meiva_meta_harness.harness.antigravity.timing_store import store_timings
from meiva_meta_harness.harness.antigravity.trajectory import DescendantSnapshot, Trajectory
from meiva_meta_harness.harness.antigravity.transcript import cli_record_root
from meiva_meta_harness.harness.antigravity.transcript.window import session_file
from meiva_meta_harness.harness.cancel import CancelReport, Sweep, observed_cancel
from meiva_meta_harness.harness.delivery import HarnessInput, InputBlock, TextBlock
from meiva_meta_harness.harness.process import ChildProbe, WaitClock, wait_gone
from meiva_meta_harness.harness.quota_error import HarnessQuotaExhaustedError
from meiva_meta_harness.harness.session.acp.transport import (
    MAX_FRAME_BYTES,
    AcpTransport,
    StdioMcpServer,
    StdioMcpToolScope,
    StreamEndError,
)
from meiva_meta_harness.harness.session.acp.transport import (
    TransportClosedError as TransportClosedError,
)

CANCEL_POLL_SECONDS = 0.02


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
# meiva:link meiva_meta_harness/harness/antigravity/docs/antigravity.md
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
    ) -> None:
        if not generation_id:
            raise ValueError("an ACP transport requires a process generation ID")
        self._config = config
        self._clock = clock
        self._mcp_scopes = mcp_scopes
        self._accepts_prompt_images = True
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
        resolved = resolve_harness_binary(config.executable[0], path_env=environ.get("PATH"))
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

    def stream_failure(self, error: BaseException, *, generation: int) -> SessionFailed:
        end = (
            error.stream_end
            if isinstance(error, StreamEndError)
            else StreamEnd(StreamEndReason.PROTOCOL_ERROR)
        )
        return SessionFailed(
            str(error), replace(end, generation=generation, exit_code=self.returncode)
        )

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
        if self._agent_id is not None:
            logger.info(
                "antigravity stderr: {}", text, agent_id=self._agent_id, harness="antigravity"
            )

    def prompt_input(self, item: HarnessInput) -> tuple[InputBlock, ...]:
        if self._accepts_prompt_images:
            return item.blocks
        text = tuple(block for block in item.blocks if isinstance(block, TextBlock))
        if not text:
            raise ValueError("Antigravity does not accept an image-only prompt")
        return text

    async def initialize(self) -> dict[str, object]:
        if self._initialized is not None:
            return self._initialized
        try:
            initialized = await self.acp.initialize()
        except (TransportClosedError, OSError) as exc:
            raise await self._startup_error(exc) from exc
        require_steering_version(initialized)
        caps = initialized.get("agentCapabilities")
        prompt = caps.get("promptCapabilities") if is_object_dict(caps) else None
        self._accepts_prompt_images = not (is_object_dict(prompt) and prompt.get("image") is False)
        self._initialized = initialized
        return initialized

    def _session_setup(
        self, mcp_servers: tuple[StdioMcpServer, ...]
    ) -> tuple[tuple[StdioMcpServer, ...], dict[str, object] | None]:
        scopes = self._mcp_scopes
        metadata: dict[str, object] | None = None
        if scopes:
            if mcp_servers:
                raise ValueError("An Antigravity MCP tool scope owns the session server list")
            mcp_servers = tuple(dict.fromkeys(scope.server for scope in scopes))
            metadata = {"antigravity": {"eagerMcpServers": [server.name for server in mcp_servers]}}
        return mcp_servers, metadata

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
            agent_id=self._agent_id if self._agent_id is not None else "-",
            harness="antigravity",
            resumed=resumed,
            spawn_ms=self._spawn_ms,
            initialize_ms=(initialized_at - opening) * 1000,
            open_session_ms=(opened_at - initialized_at) * 1000,
            set_model_ms=(configured_at - opened_at) * 1000,
            total_ms=self._spawn_ms + (configured_at - opening) * 1000,
        )

    async def open_session(
        self, *, resume: str | None, mcp_servers: tuple[StdioMcpServer, ...] = ()
    ) -> str:
        opening = self._clock.monotonic()
        _ = await self.initialize()
        initialized_at = self._clock.monotonic()
        mcp_servers, metadata = self._session_setup(mcp_servers)
        session_id = await self.acp.open_session(
            resume=resume, mcp_servers=mcp_servers, metadata=metadata
        )
        opened_at = self._clock.monotonic()
        _ = await self._set_model(session_id)
        configured_at = self._clock.monotonic()
        self._log_startup(
            opening, initialized_at, opened_at, configured_at, resumed=resume is not None
        )
        return session_id

    async def _set_model(self, session_id: str) -> None:
        _ = await self.acp.request(
            "session/set_model", {"sessionId": session_id, "modelId": self._config.model}
        )

    async def _startup_error(self, error: BaseException) -> TransportClosedError:
        await self.acp.wait_for_exit()
        minimum = ".".join(map(str, MINIMUM_ACP_VERSION))
        stderr = "\n".join(self.acp.stderr_tail)
        return TransportClosedError(
            f"agy ACP startup failed (requires agy {minimum} or later, exit={self.returncode}): "
            f"{error}\n{stderr}"
        )

    def cancel(self) -> None:
        self.acp.cancel()

    # meiva:note
    # Ask the running CLI to compact the active conversation through an ACP prompt whose text
    # is the CLI's `/compact` slash command. Returns the registered ACP request id for the session;
    # the session awaits both the ACP response and the new CHECKPOINT transcript row.
    # meiva:link meiva_meta_harness/harness/antigravity/docs/antigravity.md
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

    def reject_permission(self, request_id: int | str, params: dict[str, object]) -> None:
        self.acp.respond(request_id, _permission_outcome(params))

    def grant_scoped_permission(self, request_id: int | str, params: dict[str, object]) -> bool:
        session, pid = self.conversation_id, self.pid
        if session is None or pid is None:
            return False
        for scope in self._mcp_scopes:
            option = scope.option(params, session)
            if option is not None and scope.authorize(pid, session):
                self.acp.respond(
                    request_id, {"outcome": {"outcome": "selected", "optionId": option}}
                )
                return True
        return False

    async def flush_prompt(self) -> None:
        async with asyncio.timeout(self._config.prompt_write_seconds):
            await self.acp.flush()

    def _timing_record(self, conversation_id: str | None = None) -> Path | None:
        target = conversation_id or self.conversation_id
        home = self._environ.get("HOME")
        if not target or not home:
            return None
        return session_file(cli_record_root(Path(home)), target)

    def has_timing_record(self, *, conversation_id: str | None = None) -> bool:
        try:
            return self._timing_record(conversation_id) is not None
        except OSError:
            return False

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
        trajectory = await read_trajectory(server, target_conversation, client=self._http_client())
        try:
            record = self._timing_record(target_conversation)
            if record is not None:
                await asyncio.to_thread(store_timings, record, trajectory)
        except OSError:
            logger.opt(exception=True).warning(
                "native timing record could not be located; provider execution is unchanged",
                event="harness_timing_record_unavailable",
            )
        return trajectory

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
        return await self.acp.stream_end()


_QUOTA_RESET = re.compile(r" Resets in (?:(\d{1,3})h)?(?:(\d{1,2})m)?(?:(\d{1,2})s)?\.$")


def prompt_quota_error(error: object, now: datetime) -> HarnessQuotaExhaustedError | None:
    message = error.get("message") if is_object_dict(error) else None
    if not isinstance(message, str) or not message.startswith("Individual quota reached."):
        return None
    reset = _QUOTA_RESET.search(message)
    if reset is None or not any(reset.groups()):
        return HarnessQuotaExhaustedError(message)
    hours, minutes, seconds = (int(part or 0) for part in reset.groups())
    return HarnessQuotaExhaustedError(
        message, resets_at=now + timedelta(hours=hours, minutes=minutes, seconds=seconds)
    )
