from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

import httpx

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import (
    LIVE_SUBMIT_TIMEOUT_SECONDS,
    AntigravityServer,
    antigravity_rpc_async,
    antigravity_server_from_environment,
    discover_antigravity_server,
)
from base.lm.harness.antigravity.subagents import parse_child
from base.lm.harness.antigravity.trajectory import (
    RunStatus,
    direct_child_descendants,
    parse_trajectory,
    trajectory_summaries,
)

from .agy_port import AgyConversationPort, AgyConversationState, AgySubagentInfo

_log = logging.getLogger(__name__)

# meiva:note
# How often the bridge looks again for the language_server while the Antigravity app is not
# running. A closed desktop app is a normal state: the bridge waits for it instead of exiting.
DISCOVERY_RETRY_SECONDS: Final[float] = 30.0


def _normalize_address(raw: str) -> str:
    return raw.strip().removeprefix("http://").removeprefix("https://").rstrip("/")


def _non_empty_str(value: object) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _resolve_subagent_label(
    summary: Mapping[str, object],
    child_id: str,
    *,
    session_id: str,
    app_data_dir: Path | None,
) -> str | None:
    metadata = summary.get("trajectoryMetadata")
    spec = metadata.get("subagentSpec") if is_object_dict(metadata) else None
    if is_object_dict(spec):
        for key in ("role", "typeName"):
            if (label := _non_empty_str(spec.get(key))) is not None:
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
    return _non_empty_str(summary.get("summary"))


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
                started_at=_non_empty_str(summary_map.get("createdTime")),
                last_active_at=_non_empty_str(summary_map.get("lastModifiedTime")),
                active_workers_count=active_descendants,
            )
        )
    return tuple(results)


@dataclass(slots=True)
class HttpAgyConversationPort(AgyConversationPort):
    server: AntigravityServer | None = None
    environ: Mapping[str, str] = field(default_factory=dict[str, str])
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
        env = dict(environ or {})
        fixed: AntigravityServer | None = None
        if ls_address:
            token = (csrf_token or env.get("ANTIGRAVITY_CSRF_TOKEN") or "").strip()
            fixed = AntigravityServer(address=_normalize_address(ls_address), csrf_token=token)
        else:
            fixed = antigravity_server_from_environment(env)
        return cls(
            server=fixed,
            environ=env,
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
                self._cached_server = (
                    antigravity_server_from_environment(self.environ)
                    or await self._wait_for_server()
                )
            return self._cached_server

    async def _discover(self) -> AntigravityServer:
        if self.discover_server is not None:
            return await asyncio.to_thread(self.discover_server, self.timeout_s)
        return await asyncio.to_thread(
            discover_antigravity_server, timeout=self.timeout_s, home_dir=self.home_dir
        )

    # Discovery raises RuntimeError only when no language_server answers: the app is closed.
    async def _wait_for_server(self) -> AntigravityServer:
        waiting = False
        while True:
            try:
                server = await self._discover()
            except RuntimeError as exc:
                if not waiting:
                    _log.info(
                        "%s; waiting for the Antigravity app (retrying every %.0fs)",
                        exc,
                        DISCOVERY_RETRY_SECONDS,
                    )
                    waiting = True
                await self.sleep(DISCOVERY_RETRY_SECONDS)
                continue
            _log.info("Connected to the Antigravity language_server at %s", server.address)
            return server

    async def _rpc(self, method: str, payload: Mapping[str, object]) -> dict[str, object]:
        target = await self._resolve_server()
        try:
            return await antigravity_rpc_async(
                method,
                payload,
                server=target,
                timeout=self.timeout_s,
                client=self.http_client,
            )
        except RuntimeError:
            if self.server is None and self._cached_server is not None:
                self._cached_server = None
                target = await self._resolve_server()
                return await antigravity_rpc_async(
                    method,
                    payload,
                    server=target,
                    timeout=self.timeout_s,
                    client=self.http_client,
                )
            raise

    async def get_conversation(self, session_id: str) -> AgyConversationState:
        raw = await self._rpc("GetCascadeTrajectory", {"cascadeId": session_id})
        trajectory = parse_trajectory(raw)
        running = trajectory.status is RunStatus.RUNNING or trajectory.has_live_steps()
        return AgyConversationState(
            session_id=session_id,
            running=running,
            step_count=trajectory.num_steps,
        )

    async def list_subagents(self, session_id: str) -> tuple[AgySubagentInfo, ...]:
        raw = await self._rpc("GetAllCascadeTrajectories", {})
        summaries = trajectory_summaries(raw)
        return await asyncio.to_thread(
            _extract_subagents_from_summaries,
            summaries,
            session_id,
            app_data_dir=self.app_data_dir,
        )

    async def send_user_message(
        self, session_id: str, text: str, *, client_message_id: str
    ) -> None:
        _ = await self._rpc(
            "SendUserCascadeMessage",
            {
                "cascadeId": session_id,
                "items": [{"text": text}],
                "clientMessageId": client_message_id,
            },
        )

    async def interrupt_conversation(self, session_id: str) -> bool | None:
        del session_id
        return None
