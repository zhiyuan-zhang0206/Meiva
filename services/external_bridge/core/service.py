from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.session import AttachedRuntimeAdapter

from .bridge_state import BridgeState, BridgeStateStore
from .mcp_client import McpRpcError, McpStreamableClient
from .projector import TranscriptProjector, read_eof_cursor

_log = logging.getLogger(__name__)


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _format_wake_prompt(item: Mapping[str, object]) -> str:
    content = str(item.get("content") or "")
    principal = str(item.get("from_principal") or "user")
    if principal in {"user", "operator"} or principal.startswith("operator:"):
        return content
    alias = _as_int(item.get("from_alias"))
    sender = f"{principal} (#{alias})" if alias is not None else principal
    return f"[Meiva message from {sender}]\n{content}"


@dataclass(frozen=True, slots=True)
class ExternalBridgeConfig:
    mcp_url: str
    agent_alias: int | None
    client_name: str
    label: str | None
    session_id: str
    transcript_path: Path
    poll_interval_s: float = 0.5
    reconnect_base_s: float = 0.5
    reconnect_max_s: float = 15.0
    ack_timing: Literal["before", "after"] = "after"
    auto_display_final: bool = True
    start_from_end: bool = False


@dataclass(slots=True)
class ExternalBridgeService:
    config: ExternalBridgeConfig
    mcp: McpStreamableClient
    adapter: AttachedRuntimeAdapter
    state_store: BridgeStateStore
    clock: Callable[[], datetime]
    make_uuid: Callable[[], str]
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep
    _state: BridgeState = field(default_factory=BridgeState, init=False)
    _pending_prompts: dict[int, str] = field(default_factory=dict[int, str], init=False)
    _wake_signal: asyncio.Event = field(default_factory=asyncio.Event, init=False)
    _projector: TranscriptProjector | None = field(default=None, init=False)

    def _get_projector(self) -> TranscriptProjector:
        if self._projector is None:
            self._projector = TranscriptProjector(
                adapter=self.adapter,
                transcript_path=self.config.transcript_path,
                session_id=self.config.session_id,
                auto_display_final=self.config.auto_display_final,
            )
        return self._projector

    async def _resolve_identity(self, state: BridgeState) -> tuple[int, str]:
        alias = self.config.agent_alias or state.agent_alias
        agent_uuid = state.agent_uuid
        if alias is not None and not agent_uuid:
            try:
                status = await self.mcp.get_status(alias)
                raw_uuid = status.get("uuid")
                if isinstance(raw_uuid, str) and raw_uuid:
                    return alias, raw_uuid
            except McpRpcError:
                alias = None
        if alias is not None and agent_uuid:
            return alias, agent_uuid
        claimed = await self.mcp.claim_identity(
            self.config.client_name,
            label=(self.config.label.strip() if self.config.label else "")
            or self.config.client_name,
            harness=self.adapter.provider,
        )
        claimed_alias = _as_int(claimed.get("alias"))
        claimed_uuid = claimed.get("uuid")
        if claimed_alias is None or not isinstance(claimed_uuid, str) or not claimed_uuid:
            raise RuntimeError("claim_identity did not return valid alias and uuid")
        return claimed_alias, claimed_uuid

    async def bootstrap(self) -> BridgeState:
        state = self.state_store.load()
        if not self.mcp.client_name and self.config.client_name.strip():
            self.mcp.client_name = self.config.client_name.strip()
        _ = await self.mcp.initialize()
        alias, agent_uuid = await self._resolve_identity(state)
        _ = await self.adapter.bind(self.config.session_id)
        transcript_offset = state.transcript_offset
        transcript_inode = state.transcript_inode
        if (
            self.config.start_from_end
            and state.transcript_inode is None
            and state.transcript_offset == 0
            and self.config.transcript_path.exists()
        ):
            eof_cursor = read_eof_cursor(self.config.transcript_path)
            if eof_cursor is not None:
                transcript_offset, transcript_inode = eof_cursor
        self._state = replace(
            state,
            provider=self.adapter.provider,
            agent_alias=alias,
            agent_uuid=agent_uuid,
            session_id=self.config.session_id,
            transcript_offset=transcript_offset,
            transcript_inode=transcript_inode,
        )
        self.state_store.save(self._state)
        return self._state

    async def _deliver_inbox_item(self, item: Mapping[str, object]) -> bool:
        alias = self._state.agent_alias
        inbox_id = _as_int(item.get("id"))
        if alias is None or inbox_id is None:
            return False
        if inbox_id in self._state.processed_inbox_ids:
            return False
        prompt_text = _format_wake_prompt(item)
        if self.config.ack_timing == "before":
            _ = await self.mcp.ack_inbox([inbox_id])
        self._pending_prompts[inbox_id] = prompt_text
        self._state = replace(
            self._state,
            active_inbox_id=inbox_id,
            active_turn_key=f"inbox:{inbox_id}",
            turn_used_display_tool=False,
        )
        self.state_store.save(self._state)
        _ = await self.adapter.deliver_wake(
            self.config.session_id,
            prompt_text,
            client_message_id=f"meiva-inbox-{inbox_id}-{self.make_uuid()}",
        )
        if self.config.ack_timing == "after":
            _ = await self.mcp.ack_inbox([inbox_id])
        self._state = self._state.with_processed_inbox(inbox_id)
        self.state_store.save(self._state)
        self._wake_signal.set()
        return True

    async def drain_inbox_once(self) -> int:
        alias = self._state.agent_alias
        if alias is None:
            raise RuntimeError("ExternalBridgeService.bootstrap() must run before draining inbox")
        messages = await self.mcp.get_inbox(
            unread_only=True,
            after_id=self._state.last_acked_inbox_id,
        )
        delivered = 0
        for msg in messages:
            if await self._deliver_inbox_item(msg):
                delivered += 1
        return delivered

    async def project_once(self) -> tuple[int, int]:
        alias = self._state.agent_alias
        if alias is None:
            raise RuntimeError(
                "ExternalBridgeService.bootstrap() must run before projecting transcript"
            )
        result = self._get_projector().poll(
            self._state, pending_inbox_prompts=self._pending_prompts
        )
        step_count = 0
        for batch in result.batches:
            _ = await self.mcp.report_work_steps(
                [step.to_wire() for step in batch.steps],
                turn_key=batch.turn_key,
                inbox_id=batch.inbox_id,
            )
            step_count += len(batch.steps)
        for reply in result.replies:
            _ = await self.mcp.display_to_user(
                reply.content,
                inbox_id=reply.inbox_id,
                operation_key=reply.operation_key,
            )
        if result.next_state != self._state:
            self._state = result.next_state
            self.state_store.save(self._state)
        return step_count, len(result.replies)

    async def _handle_sse_event(self, event_id: int | None, payload: Mapping[str, object]) -> None:
        if event_id is not None and event_id > self._state.last_sse_event_id:
            self._state = replace(self._state, last_sse_event_id=event_id)
            self.state_store.save(self._state)
        if payload.get("event_type") != "inbox_message":
            return
        inner = payload.get("payload")
        if is_object_dict(inner) and _as_int(inner.get("inbox_id")) is not None:
            msg: dict[str, object] = {
                "id": inner.get("inbox_id"),
                "from_principal": inner.get("from_principal"),
                "from_alias": inner.get("from_alias"),
                "content": inner.get("content"),
            }
            _ = await self._deliver_inbox_item(msg)
        else:
            _ = await self.drain_inbox_once()

    async def _wake_loop(self, stop_event: asyncio.Event) -> None:
        delay = self.config.reconnect_base_s
        while not stop_event.is_set():
            agent_uuid = self._state.agent_uuid
            if not agent_uuid:
                return
            try:
                _ = await self.drain_inbox_once()
                async for event in self.mcp.iter_sse_events(
                    agent_uuid, last_event_id=self._state.last_sse_event_id
                ):
                    if stop_event.is_set():
                        return
                    delay = self.config.reconnect_base_s
                    await self._handle_sse_event(event.id, event.data)
            except (httpx.HTTPError, McpRpcError, OSError) as exc:
                _log.warning("SSE wake stream interrupted (%s); reconnecting", exc)
            if stop_event.is_set():
                return
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    _ = await stop_event.wait()
            delay = min(self.config.reconnect_max_s, delay * 2)

    async def _projection_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            try:
                _ = await self.project_once()
            except (httpx.HTTPError, McpRpcError, OSError) as exc:
                _log.warning("Transcript projection step failed: %s", exc)
            self._wake_signal.clear()
            with suppress(TimeoutError):
                async with asyncio.timeout(self.config.poll_interval_s):
                    _ = await self._wake_signal.wait()

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        stopper = stop_event or asyncio.Event()
        _ = await self.bootstrap()
        _ = await self.drain_inbox_once()
        _ = await self.project_once()
        try:
            async with asyncio.TaskGroup() as group:
                wake_task = group.create_task(self._wake_loop(stopper))
                proj_task = group.create_task(self._projection_loop(stopper))
                _ = await stopper.wait()
                self._wake_signal.set()
                _ = wake_task.cancel()
                _ = proj_task.cancel()
        finally:
            with suppress(McpRpcError, httpx.HTTPError, RuntimeError):
                await self.mcp.close_session()
