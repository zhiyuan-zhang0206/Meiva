from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from functools import partial
from http.client import HTTPException, HTTPResponse
from itertools import islice
from pathlib import Path
from typing import Final, Protocol

import httpx
import psutil

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.harness_binaries import resolve_user_home
from base.lm.harness.antigravity.app_state import (
    AgyConversationPort,
    AgyConversationState,
    AgySubagentInfo,
    non_empty_str,
    subagent_role,
)
from base.lm.harness.antigravity.subagents import parse_child
from base.lm.harness.antigravity.trajectory import (
    AgyInterfaceError,
    DescendantSnapshot,
    RunStatus,
    Trajectory,
    direct_child_descendants,
    live_step_status,
    parse_trajectory,
    trajectory_summaries,
)

__all__ = [
    "AGY_VERSION_PREMISE",
    "LIVE_SUBMIT_TIMEOUT_SECONDS",
    "AntigravityServer",
    "HttpAgyConversationPort",
    "antigravity_rpc",
    "antigravity_server_from_environment",
    "discover_antigravity_server",
    "discover_process_antigravity_server",
]

_ANTIGRAVITY_SERVICE_PREFIX = "/exa.language_server_pb.LanguageServerService/"
_ANTIGRAVITY_PROBE_TIMEOUT_SECONDS = 0.5
LIVE_SUBMIT_TIMEOUT_SECONDS = 5.0


# meiva:note
# Local Antigravity language_server Connect endpoint and CSRF token.
@dataclass(frozen=True)
class AntigravityServer:
    address: str
    csrf_token: str


def _extract_csrf_token(cmdline: list[str]) -> str | None:
    for idx, arg in enumerate(cmdline):
        if arg == "--csrf_token" and idx + 1 < len(cmdline) and cmdline[idx + 1].strip():
            return cmdline[idx + 1].strip()
        if arg.startswith("--csrf_token="):
            value = arg.removeprefix("--csrf_token=").strip()
            if value:
                return value
    return None


def _is_antigravity_language_server(name: str, cmdline: list[str]) -> bool:
    if name.lower().startswith("language_server"):
        return True
    if cmdline:
        exe_name = Path(cmdline[0]).name.lower()
        return exe_name.startswith("language_server")
    return False


class _ListeningAddress(Protocol):
    @property
    def port(self) -> int: ...


class _ListeningConnection(Protocol):
    @property
    def status(self) -> str: ...

    @property
    def laddr(self) -> _ListeningAddress | tuple[()] | None: ...


class _ProcessCandidate(Protocol):
    def net_connections(self, kind: str = ...) -> Iterable[_ListeningConnection]: ...


# meiva:note
# Candidate Antigravity servers inspected from listening processes.
def _process_candidate_servers(proc: _ProcessCandidate) -> list[AntigravityServer]:
    try:
        info: dict[str, object] = getattr(proc, "info", {})
        raw_cmd = info.get("cmdline")
        cmdline: list[str] = [str(arg) for arg in raw_cmd] if is_object_list(raw_cmd) else []
        name = str(info.get("name") or "")
        if not _is_antigravity_language_server(name, cmdline):
            return []
        csrf_token = _extract_csrf_token(cmdline)
        if not csrf_token:
            return []
        ports = sorted(
            {
                int(conn.laddr.port)
                for conn in proc.net_connections(kind="inet")
                if conn.status == psutil.CONN_LISTEN
                and conn.laddr
                and not isinstance(conn.laddr, tuple)
            }
        )
    except (psutil.Error, OSError, ValueError):
        return []
    return [AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=csrf_token) for port in ports]


def _is_valid_port(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if 1 <= value <= 65535:
        return value
    return None


def _read_hub_daemon_server(
    path: Path,
    *,
    pid_exists: Callable[[int], bool],
) -> AntigravityServer | None:
    try:
        if not path.is_file():
            return None
        raw = path.read_text(encoding="utf-8")
        parsed: object = object_of(json.loads, raw)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not is_object_dict(parsed):
        return None
    raw_token = parsed.get("csrfToken")
    if not isinstance(raw_token, str):
        return None
    csrf_token = raw_token.strip()
    if not csrf_token:
        return None
    http_port = _is_valid_port(parsed.get("httpPort"))
    if http_port is None:
        return None
    raw_pid = parsed.get("pid")
    if raw_pid is not None:
        if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 0:
            return None
        try:
            if not pid_exists(raw_pid):
                return None
        except (psutil.Error, OSError):
            return None
    return AntigravityServer(address=f"127.0.0.1:{http_port}", csrf_token=csrf_token)


def _daemon_hub_candidates(
    daemon_dir: Path,
    *,
    pid_exists: Callable[[int], bool],
) -> Iterator[AntigravityServer]:
    try:
        if not daemon_dir.is_dir():
            return
        paths = sorted(daemon_dir.glob("hub_*.json"))
    except OSError:
        return
    for path in paths:
        candidate = _read_hub_daemon_server(path, pid_exists=pid_exists)
        if candidate is not None:
            yield candidate


def _probe_antigravity_server(candidate: AntigravityServer, timeout: float) -> bool:
    try:
        _ = antigravity_rpc("GetWorkspaceInfos", {}, server=candidate, timeout=timeout)
        return True
    except (OSError, RuntimeError, ValueError):
        return False


def antigravity_server_from_environment(environment: Mapping[str, str]) -> AntigravityServer | None:
    address = (environment.get("ANTIGRAVITY_LS_ADDRESS") or "").strip()
    token = (environment.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
    return AntigravityServer(address=address, csrf_token=token) if address and token else None


def discover_antigravity_server(
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    daemon_dir: Path | None = None,
    home_dir: Path | None = None,
    pid_exists: Callable[[int], bool] = psutil.pid_exists,
    probe: Callable[[AntigravityServer, float], bool] = _probe_antigravity_server,
    process_iter: Callable[[list[str]], Iterable[_ProcessCandidate]] = psutil.process_iter,
) -> AntigravityServer:
    probe_timeout = min(timeout, _ANTIGRAVITY_PROBE_TIMEOUT_SECONDS)
    resolved_daemon_dir = (
        daemon_dir
        if daemon_dir is not None
        else resolve_user_home(home_dir) / ".gemini" / "antigravity" / "daemon"
    )
    for candidate in _daemon_hub_candidates(resolved_daemon_dir, pid_exists=pid_exists):
        if probe(candidate, probe_timeout):
            return candidate
    for proc in process_iter(["pid", "name", "cmdline"]):
        for candidate in _process_candidate_servers(proc):
            if probe(candidate, probe_timeout):
                return candidate
    raise RuntimeError(
        "No running Antigravity language_server with an HTTP Connect endpoint was found on this machine"
    )


def _listening_ports_for_process_tree(pid: int) -> list[int]:
    try:
        root = psutil.Process(pid)
        procs = [root, *root.children(recursive=True)]
    except psutil.Error:
        return []
    ports: set[int] = set()
    for proc in procs:
        with contextlib.suppress(psutil.Error, OSError, ValueError):
            for conn in proc.net_connections(kind="inet"):
                if conn.status == psutil.CONN_LISTEN and conn.laddr:
                    ports.add(int(conn.laddr.port))
    return sorted(ports)


# meiva:note
# Resolve the in-process Connect JSON-RPC endpoint of a specific `agy` child process
# configured via `ANTIGRAVITY_SERVER_CSRF_TOKEN`.
def discover_process_antigravity_server(
    pid: int,
    csrf_token: str,
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
) -> AntigravityServer:
    probe_timeout = min(timeout, _ANTIGRAVITY_PROBE_TIMEOUT_SECONDS)
    for port in _listening_ports_for_process_tree(pid):
        candidate = AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=csrf_token)
        if _probe_antigravity_server(candidate, probe_timeout):
            return candidate
    raise RuntimeError(f"No Antigravity Connect RPC endpoint responded for process {pid}")


async def find_process_rpc_server(pid: int, csrf_token: str) -> AntigravityServer | None:
    for port in await asyncio.to_thread(_listening_ports_for_process_tree, pid):
        candidate = AntigravityServer(address=f"127.0.0.1:{port}", csrf_token=csrf_token)
        try:
            _ = await antigravity_rpc_async(
                "GetWorkspaceInfos",
                {},
                server=candidate,
                timeout=_ANTIGRAVITY_PROBE_TIMEOUT_SECONDS,
            )
        except (OSError, RuntimeError, ValueError):
            continue
        return candidate
    return None


# meiva:note
# The private trajectory reply is used for native timing and live background state.
# meiva:link base/lm/harness/antigravity/docs/antigravity.md
AGY_VERSION_PREMISE = "1.5.14"


def _read_body(
    opener: Callable[[urllib.request.Request], AbstractContextManager[HTTPResponse]],
    request: urllib.request.Request,
) -> bytes:
    with opener(request) as response:
        return response.read()


def _rpc_request(
    payload: Mapping[str, object], server: AntigravityServer
) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(dict(payload)).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "Connect-Protocol-Version": "1",
        "x-codeium-csrf-token": server.csrf_token,
    }
    return body, headers


def _rpc_object(method: str, content: bytes) -> dict[str, object]:
    raw = content.decode("utf-8")
    parsed: object = object_of(json.loads, raw) if raw.strip() else {}
    if not is_object_dict(parsed):
        raise RuntimeError(f"Antigravity {method} returned non-object JSON")
    return parsed


class AgyPreSubmitError(RuntimeError):
    """The RPC did not establish a connection on which to submit the request."""


async def _bounded_rpc_body(
    client: httpx.AsyncClient,
    url: str,
    *,
    body: bytes,
    headers: Mapping[str, str],
    timeout: float,
    max_bytes: int,
) -> bytes:
    async with client.stream(
        "POST", url, content=body, headers=headers, timeout=timeout, follow_redirects=False
    ) as response:
        _ = response.raise_for_status()
        content = bytearray()
        async for chunk in response.aiter_bytes():
            if len(content) + len(chunk) > max_bytes:
                raise AgyInterfaceError("Antigravity trajectory exceeds the response limit")
            content.extend(chunk)
        return bytes(content)


async def _post_rpc_bytes(
    method: str,
    payload: Mapping[str, object],
    *,
    server: AntigravityServer,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
    max_bytes: int | None = None,
) -> bytes:
    url = f"http://{server.address}{_ANTIGRAVITY_SERVICE_PREFIX}{method}"
    body, headers = _rpc_request(payload, server)
    try:
        async with asyncio.timeout(timeout):
            if max_bytes is not None:
                if client is not None:
                    return await _bounded_rpc_body(
                        client,
                        url,
                        body=body,
                        headers=headers,
                        timeout=timeout,
                        max_bytes=max_bytes,
                    )
                async with httpx.AsyncClient(trust_env=False, timeout=timeout) as owned:
                    return await _bounded_rpc_body(
                        owned, url, body=body, headers=headers, timeout=timeout, max_bytes=max_bytes
                    )
            if client is not None:
                response = await client.post(
                    url, content=body, headers=headers, timeout=timeout, follow_redirects=False
                )
                _ = response.raise_for_status()
                return response.content
            async with httpx.AsyncClient(trust_env=False, timeout=timeout) as owned:
                response = await owned.post(url, content=body, headers=headers)
                _ = response.raise_for_status()
                return response.content
    except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
        raise AgyPreSubmitError(f"Antigravity {method} HTTP request failed: {exc}") from exc
    except httpx.HTTPError as exc:
        raise RuntimeError(f"Antigravity {method} HTTP request failed: {exc}") from exc


async def antigravity_rpc_async(
    method: str,
    payload: Mapping[str, object],
    *,
    server: AntigravityServer,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
    max_bytes: int | None = None,
) -> dict[str, object]:
    raw = await _post_rpc_bytes(
        method, payload, server=server, timeout=timeout, client=client, max_bytes=max_bytes
    )
    return await asyncio.to_thread(_rpc_object, method, raw)


# meiva:note
# Call one Connect JSON-RPC method on the local Antigravity language_server.
def antigravity_rpc(
    method: str,
    payload: Mapping[str, object],
    *,
    server: AntigravityServer | None = None,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
) -> dict[str, object]:
    target = server or discover_antigravity_server(timeout=timeout)
    body, headers = _rpc_request(payload, target)
    req = urllib.request.Request(
        f"http://{target.address}{_ANTIGRAVITY_SERVICE_PREFIX}{method}",
        data=body,
        headers=headers,
        method="POST",
    )
    try:
        raw = _read_body(partial(urllib.request.urlopen, timeout=timeout), req)
    except urllib.error.HTTPError as exc:
        detail = ""
        with exc, contextlib.suppress(OSError, HTTPException, ValueError):
            detail = exc.read().decode("utf-8", errors="replace").strip()
        raise RuntimeError(
            f"Antigravity {method} failed (HTTP {exc.code}): {detail or exc.reason}"
        ) from exc
    except HTTPException as exc:
        raise RuntimeError(
            f"Antigravity {method} returned an invalid HTTP response: {exc}"
        ) from exc
    return _rpc_object(method, raw)


def _parse_trajectory_bytes(content: bytes) -> Trajectory:
    return parse_trajectory(_rpc_object("GetCascadeTrajectory", content))


def _parse_summaries_bytes(content: bytes) -> dict[str, object]:
    return trajectory_summaries(_rpc_object("GetAllCascadeTrajectories", content))


def _parse_descendant_snapshot_bytes(content: bytes, parent: str) -> DescendantSnapshot:
    return direct_child_descendants(_parse_summaries_bytes(content), parent)


async def read_trajectory(
    server: AntigravityServer,
    conversation_id: str,
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
    max_bytes: int | None = None,
) -> Trajectory:
    raw = await _post_rpc_bytes(
        "GetCascadeTrajectory",
        {"cascadeId": conversation_id},
        server=server,
        timeout=timeout,
        client=client,
        max_bytes=max_bytes,
    )
    return await asyncio.to_thread(_parse_trajectory_bytes, raw)


async def read_trajectory_summaries(
    server: AntigravityServer,
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
    max_bytes: int | None = None,
) -> dict[str, object]:
    raw = await _post_rpc_bytes(
        "GetAllCascadeTrajectories",
        {},
        server=server,
        timeout=timeout,
        client=client,
        max_bytes=max_bytes,
    )
    return await asyncio.to_thread(_parse_summaries_bytes, raw)


async def read_cascade_running(
    server: AntigravityServer,
    cascade: str,
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> bool:
    summaries = await read_trajectory_summaries(
        server, timeout=timeout, client=client, max_bytes=4 * 1024 * 1024
    )
    summary = summaries.get(cascade)
    if not is_object_dict(summary):
        raise AgyInterfaceError("The selected Cascade is absent from trajectory summaries")
    raw_status = summary.get("status")
    if RunStatus.summary_is_active(raw_status):
        return True
    _ = RunStatus.from_wire(raw_status, source="GetAllCascadeTrajectories")
    unfinished = summary.get("notFullyIdle", False)
    if not isinstance(unfinished, bool):
        raise AgyInterfaceError("Cascade summary has invalid notFullyIdle")
    if not unfinished:
        return False
    # A top-level idle Cascade can have live steps. Fully-idle also includes
    # other provider work, so inspect only step statuses in this ambiguous case.
    raw = await _post_rpc_bytes(
        "GetCascadeTrajectorySteps",
        {
            "cascadeId": cascade,
            "trajectoryVerbosity": "CLIENT_TRAJECTORY_VERBOSITY_PROD_UI",
            "disableRehydration": True,
        },
        server=server,
        timeout=timeout,
        client=client,
        max_bytes=32 * 1024 * 1024,
    )
    payload = await asyncio.to_thread(_rpc_object, "GetCascadeTrajectorySteps", raw)
    steps = payload.get("steps", [])
    count = summary.get("stepCount", 0)
    if (
        not is_object_list(steps)
        or type(count) is not int
        or len(steps) < count
        or not all(is_object_dict(step) for step in steps)
    ):
        raise AgyInterfaceError("Cascade returned incomplete step statuses")
    return any(is_object_dict(step) and live_step_status(step.get("status")) for step in steps)


async def read_descendant_snapshot(
    server: AntigravityServer,
    parent: str,
    *,
    timeout: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
    client: httpx.AsyncClient | None = None,
) -> DescendantSnapshot:
    raw = await _post_rpc_bytes(
        "GetAllCascadeTrajectories", {}, server=server, timeout=timeout, client=client
    )
    return await asyncio.to_thread(_parse_descendant_snapshot_bytes, raw, parent)


async def probe_descendant(
    server: AntigravityServer,
    child: str,
    timeout: float,
    *,
    client: httpx.AsyncClient | None = None,
) -> bool:
    try:
        snap = await read_trajectory(server, child, timeout=timeout, client=client)
    except (OSError, RuntimeError, ValueError):
        return False
    return snap.is_live()


async def first_live_descendant(
    server: AntigravityServer,
    candidates: tuple[str, ...],
    *,
    concurrency: int,
    timeout: float,
    current: Callable[[], bool],
    client: httpx.AsyncClient | None = None,
) -> str | None:
    children = iter(candidates)
    async with asyncio.TaskGroup() as probes:

        async def probe(child: str) -> str | None:
            return child if await probe_descendant(server, child, timeout, client=client) else None

        pending = {probes.create_task(probe(child)) for child in islice(children, concurrency)}
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            live = next((child for task in done if (child := task.result()) is not None), None)
            if live is not None or not current():
                for task in pending:
                    _ = task.cancel()
                return live
            pending.update(
                probes.create_task(probe(child)) for child in islice(children, len(done))
            )
    return None


_log = logging.getLogger(__name__)


# meiva:note
# How often the bridge looks again for the language_server while the Antigravity app is not
# running. A closed desktop app is a normal state: the bridge waits for it instead of exiting.
DISCOVERY_RETRY_SECONDS: Final[float] = 30.0


async def wait_for_antigravity_server(
    discover: Callable[[], Awaitable[AntigravityServer]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> AntigravityServer:
    waiting = False
    while True:
        try:
            server = await discover()
        except RuntimeError as error:
            if not waiting:
                _log.info(
                    "%s; waiting for the Antigravity app (retrying every %.0fs)",
                    error,
                    DISCOVERY_RETRY_SECONDS,
                )
                waiting = True
            await sleep(DISCOVERY_RETRY_SECONDS)
            continue
        _log.info("Connected to the Antigravity language_server at %s", server.address)
        return server


def _resolve_subagent_label(
    summary: Mapping[str, object],
    child_id: str,
    *,
    session_id: str,
    app_data_dir: Path | None,
) -> str | None:
    if (label := subagent_role(summary)) is not None:
        return label
    if app_data_dir is not None:
        meta_path = (
            app_data_dir
            / "brain"
            / session_id
            / ".system_generated"
            / "subagents"
            / f"{child_id}.json"
        )
        if meta_path.is_file():
            child = parse_child(object_of(json.loads, meta_path.read_text(encoding="utf-8")))
            if child is not None and child.label:
                return child.label
    return non_empty_str(summary.get("summary"))


def _extract_subagents_from_summaries(
    summaries: Mapping[str, object],
    session_id: str,
    *,
    app_data_dir: Path | None = None,
) -> tuple[AgySubagentInfo, ...]:
    snapshot = direct_child_descendants(summaries, session_id)
    results: list[AgySubagentInfo] = []
    for child_id, active_descendants in snapshot.active_descendants.items():
        raw_summary = summaries.get(child_id)
        summary_map = raw_summary if is_object_dict(raw_summary) else {}
        results.append(
            AgySubagentInfo(
                external_id=child_id,
                running=child_id in snapshot.active_direct,
                label=_resolve_subagent_label(
                    summary_map,
                    child_id,
                    session_id=session_id,
                    app_data_dir=app_data_dir,
                ),
                started_at=non_empty_str(summary_map.get("createdTime")),
                last_active_at=non_empty_str(summary_map.get("lastModifiedTime")),
                active_workers_count=active_descendants,
            )
        )
    return tuple(results)


@dataclass(slots=True)
class HttpAgyConversationPort(AgyConversationPort):
    server: AntigravityServer | None = None
    http_client: httpx.AsyncClient | None = None
    timeout_s: float = LIVE_SUBMIT_TIMEOUT_SECONDS
    home_dir: Path | None = None
    app_data_dir: Path | None = None
    discover_server: Callable[[float], AntigravityServer] | None = None
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    _cached_server: AntigravityServer | None = field(default=None, init=False)
    _discovery: asyncio.Lock = field(default_factory=asyncio.Lock, init=False)

    @classmethod
    def from_endpoint(
        cls,
        *,
        ls_address: str | None = None,
        csrf_token: str | None = None,
        environ: Mapping[str, str] | None = None,
        http_client: httpx.AsyncClient | None = None,
        timeout_s: float = LIVE_SUBMIT_TIMEOUT_SECONDS,
        home_dir: Path | None = None,
        app_data_dir: Path | None = None,
    ) -> HttpAgyConversationPort:
        env = environ or {}
        if ls_address:
            token = (csrf_token or env.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
            fixed = AntigravityServer(
                address=ls_address.strip()
                .removeprefix("http://")
                .removeprefix("https://")
                .rstrip("/"),
                csrf_token=token,
            )
        else:
            fixed = antigravity_server_from_environment(env)
        return cls(
            server=fixed,
            http_client=http_client,
            timeout_s=timeout_s,
            home_dir=home_dir,
            app_data_dir=app_data_dir,
        )

    async def _resolve_server(self) -> AntigravityServer:
        if self.server is not None:
            return self.server
        async with self._discovery:
            if self._cached_server is None:
                self._cached_server = await wait_for_antigravity_server(
                    self._discover, sleep=self.sleep
                )
            return self._cached_server

    async def _discover(self) -> AntigravityServer:
        if self.discover_server is not None:
            return await asyncio.to_thread(self.discover_server, self.timeout_s)
        return await asyncio.to_thread(
            discover_antigravity_server, timeout=self.timeout_s, home_dir=self.home_dir
        )

    async def _call[T](
        self,
        operation: Callable[[AntigravityServer], Awaitable[T]],
    ) -> T:
        target = await self._resolve_server()
        try:
            return await operation(target)
        except AgyInterfaceError:
            raise
        except RuntimeError:
            if self.server is not None:
                raise
            if self._cached_server is target:
                self._cached_server = None
            return await operation(await self._resolve_server())

    async def get_conversation(self, session_id: str) -> AgyConversationState:
        trajectory = await self._call(
            partial(
                read_trajectory,
                conversation_id=session_id,
                timeout=self.timeout_s,
                client=self.http_client,
            )
        )
        return AgyConversationState(
            session_id=session_id, running=trajectory.is_live(), step_count=trajectory.num_steps
        )

    async def list_subagents(self, session_id: str) -> tuple[AgySubagentInfo, ...]:
        summaries = await self._call(
            partial(read_trajectory_summaries, timeout=self.timeout_s, client=self.http_client)
        )
        return await asyncio.to_thread(
            _extract_subagents_from_summaries, summaries, session_id, app_data_dir=self.app_data_dir
        )

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> dict[str, object]:
        payload = {
            "cascadeId": session_id,
            "items": [{"text": text}],
            "clientMessageId": client_message_id,
        }
        # Keep the desktop bridge's in-process retry on the same client message ID.
        return await self._call(
            lambda target: antigravity_rpc_async(
                "SendUserCascadeMessage",
                payload,
                server=target,
                timeout=self.timeout_s,
                client=self.http_client,
            ),
        )

    async def interrupt_conversation(self, session_id: str) -> bool | None:
        del session_id
        return None
