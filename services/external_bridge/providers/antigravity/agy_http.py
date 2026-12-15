from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from base.lm.harness.antigravity.rpc import (
    LIVE_SUBMIT_TIMEOUT_SECONDS,
    AntigravityServer,
    antigravity_rpc_async,
    antigravity_server_from_environment,
    discover_antigravity_server,
)
from base.lm.harness.antigravity.trajectory import RunStatus, parse_trajectory

from .agy_port import AgyConversationPort, AgyConversationState


def _normalize_address(raw: str) -> str:
    return raw.strip().removeprefix("http://").removeprefix("https://").rstrip("/")


@dataclass(slots=True)
class HttpAgyConversationPort(AgyConversationPort):
    server: AntigravityServer | None = None
    environ: Mapping[str, str] = field(default_factory=dict[str, str])
    http_client: httpx.AsyncClient | None = None
    timeout_s: float = LIVE_SUBMIT_TIMEOUT_SECONDS
    home_dir: Path | None = None
    discover_server: Callable[[float], AntigravityServer] | None = None
    _cached_server: AntigravityServer | None = field(default=None, init=False)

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
        )

    async def _resolve_server(self) -> AntigravityServer:
        if self.server is not None:
            return self.server
        if self._cached_server is not None:
            return self._cached_server
        env_server = antigravity_server_from_environment(self.environ)
        if env_server is not None:
            self._cached_server = env_server
            return env_server
        if self.discover_server is not None:
            discovered = await asyncio.to_thread(self.discover_server, self.timeout_s)
        else:
            discovered = await asyncio.to_thread(
                discover_antigravity_server, timeout=self.timeout_s, home_dir=self.home_dir
            )
        self._cached_server = discovered
        return discovered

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
