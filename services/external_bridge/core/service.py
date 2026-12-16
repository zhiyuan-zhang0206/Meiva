from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Mapping
from contextlib import suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

import httpx

from base.host.boundary.json_values import is_object_dict
from base.lm.harness.session import AttachedRuntimeAdapter

from .bridge_state import BridgeState, BridgeStateStore
from .mcp_client import McpRpcError, McpStreamableClient
from .projector import ProjectionResult, TranscriptProjector, read_eof_cursor

_log = logging.getLogger(__name__)


type _SubagentKey = tuple[str, str, str | None, str | None, str | None, int]
type _RuntimeKey = tuple[str, tuple[_SubagentKey, ...]]


def _as_int(value: object) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _stat_inode(path: Path) -> int | None:
    try:
        return path.stat().st_ino
    except OSError:
        return None


# meiva:note
# A state saved before the cursor recorded its transcript path can still tell a replaced
# transcript by its inode: the same configured path now names a different file.
def _legacy_inode_changed(state: BridgeState, current_inode: int | None) -> bool:
    return (
        state.transcript_path is None
        and state.transcript_inode is not None
        and current_inode is not None
        and current_inode != state.transcript_inode
    )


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
    _last_runtime_key: _RuntimeKey | None = field(default=None, init=False)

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

    def _resolve_transcript_cursor(self, state: BridgeState) -> tuple[int, int | None]:
        configured_path = str(self.config.transcript_path)
        current_inode = _stat_inode(self.config.transcript_path)
        path_changed = (
            state.transcript_path is not None and state.transcript_path != configured_path
        )
        legacy_inode_changed = _legacy_inode_changed(state, current_inode)
        fresh_cursor = state.transcript_inode is None and state.transcript_offset == 0
        if self.config.start_from_end and (fresh_cursor or path_changed or legacy_inode_changed):
            self._projector = None
            if current_inode is not None:
                eof_cursor = read_eof_cursor(self.config.transcript_path)
                if eof_cursor is not None:
                    return eof_cursor
            if path_changed or legacy_inode_changed:
                return 0, None
            return state.transcript_offset, state.transcript_inode
        if path_changed:
            self._projector = None
            return 0, None
        return state.transcript_offset, state.transcript_inode

    async def bootstrap(self) -> BridgeState:
        state = self.state_store.load()
        if not self.mcp.client_name and self.config.client_name.strip():
            self.mcp.client_name = self.config.client_name.strip()
        _ = await self.mcp.initialize()
        alias, agent_uuid = await self._resolve_identity(state)
        _ = await self.adapter.bind(self.config.session_id)
        transcript_offset, transcript_inode = self._resolve_transcript_cursor(state)
        self._pending_prompts.update(dict(state.pending_inbox_prompts))
        self._state = replace(
            state,
            provider=self.adapter.provider,
            agent_alias=alias,
            agent_uuid=agent_uuid,
            session_id=self.config.session_id,
            transcript_path=str(self.config.transcript_path),
            transcript_offset=transcript_offset,
            transcript_inode=transcript_inode,
        )
        self.state_store.save(self._state)
        _log.info(
            "Bridge bootstrap bound #%s (%s) client_name=%s mcp_session_id=%s session_id=%s offset=%d",
            alias,
            agent_uuid,
            self.mcp.client_name or self.config.client_name,
            self.mcp.session_id or "-",
            self.config.session_id,
            transcript_offset,
        )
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
        next_state = self._state.with_pending_prompt(inbox_id, prompt_text)
        if next_state.active_inbox_id is None and next_state.active_turn_key is None:
            next_state = replace(
                next_state,
                active_inbox_id=inbox_id,
                active_turn_key=f"inbox:{inbox_id}",
                turn_used_display_tool=False,
                active_turn_started=False,
            )
        self._state = next_state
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
        _log.info(
            "Wake delivered inbox_id=%d alias=#%s session_id=%s ack_timing=%s active_inbox_id=%s",
            inbox_id,
            alias,
            self.config.session_id,
            self.config.ack_timing,
            self._state.active_inbox_id,
        )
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

    def _commit_projection(self, result: ProjectionResult) -> None:
        for consumed_id in result.consumed_inbox_ids:
            _ = self._pending_prompts.pop(consumed_id, None)
        current = self._state
        next_projection = result.next_state
        preserve_wake_armed = (
            next_projection.active_turn_key is None and current.active_turn_key is not None
        )
        merged = replace(
            current,
            transcript_offset=next_projection.transcript_offset,
            transcript_inode=next_projection.transcript_inode,
            turn_counter=next_projection.turn_counter,
            displayed_operation_keys=next_projection.displayed_operation_keys,
            active_turn_key=(
                current.active_turn_key if preserve_wake_armed else next_projection.active_turn_key
            ),
            active_inbox_id=(
                current.active_inbox_id if preserve_wake_armed else next_projection.active_inbox_id
            ),
            turn_used_display_tool=(
                current.turn_used_display_tool
                if preserve_wake_armed
                else next_projection.turn_used_display_tool
            ),
            active_turn_started=(
                current.active_turn_started
                if preserve_wake_armed
                else next_projection.active_turn_started
            ),
        ).without_pending_prompts(result.consumed_inbox_ids)
        if merged != current:
            self._state = merged
            self.state_store.save(self._state)

    async def project_once(self) -> tuple[int, int]:
        alias = self._state.agent_alias
        if alias is None:
            raise RuntimeError(
                "ExternalBridgeService.bootstrap() must run before projecting transcript"
            )
        result = self._get_projector().poll(
            self._state, pending_inbox_prompts=dict(self._pending_prompts)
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
        self._commit_projection(result)
        if step_count or result.replies:
            _log.info(
                "Projected transcript steps=%d replies=%d inbox_id=%s turn_key=%s",
                step_count,
                len(result.replies),
                self._state.active_inbox_id,
                self._state.active_turn_key or "-",
            )
        return step_count, len(result.replies)

    async def sync_runtime_state(self, *, force_resync: bool = False) -> bool:
        if self._state.agent_alias is None:
            raise RuntimeError(
                "ExternalBridgeService.bootstrap() must run before syncing runtime state"
            )
        state = await self.adapter.get_state(self.config.session_id)
        if state.run_state != "RUN_STATE_RUNNING" and self._get_projector().has_open_calls():
            now_iso = self.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")
            for batch in self._get_projector().settle_open_calls(ended_at=now_iso):
                _ = await self.mcp.report_work_steps(
                    [step.to_wire() for step in batch.steps],
                    turn_key=batch.turn_key,
                    inbox_id=batch.inbox_id,
                )
        runtime_status = "running" if state.run_state == "RUN_STATE_RUNNING" else "online"
        subagent_wires: list[dict[str, object]] = []
        subagent_keys: list[_SubagentKey] = []
        for sub in state.subagents:
            wire: dict[str, object] = {
                "external_id": sub.external_id,
                "status": sub.status,
            }
            if sub.label is not None:
                wire["label"] = sub.label
            if sub.started_at is not None:
                wire["started_at"] = sub.started_at
            if sub.last_active_at is not None:
                wire["last_active_at"] = sub.last_active_at
            if sub.active_workers_count > 0:
                wire["active_workers_count"] = sub.active_workers_count
            subagent_wires.append(wire)
            subagent_keys.append(
                (
                    sub.external_id,
                    sub.status,
                    sub.label,
                    sub.started_at,
                    sub.last_active_at,
                    sub.active_workers_count,
                )
            )
        runtime_key: _RuntimeKey = (runtime_status, tuple(sorted(subagent_keys)))
        if not force_resync and runtime_key == self._last_runtime_key:
            return False
        _ = await self.mcp.report_runtime_state(status=runtime_status, subagents=subagent_wires)
        self._last_runtime_key = runtime_key
        return True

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
                _log.info(
                    "SSE wake stream connecting agent_uuid=%s last_event_id=%d client_name=%s mcp_session_id=%s",
                    agent_uuid,
                    self._state.last_sse_event_id,
                    self.mcp.client_name or self.config.client_name,
                    self.mcp.session_id or "-",
                )
                async for event in self.mcp.iter_sse_events(
                    agent_uuid, last_event_id=self._state.last_sse_event_id
                ):
                    if stop_event.is_set():
                        return
                    delay = self.config.reconnect_base_s
                    await self._handle_sse_event(event.id, event.data)
            except (httpx.HTTPError, McpRpcError, OSError) as exc:
                _log.warning(
                    "SSE wake stream interrupted (%s); reconnecting in %.1fs "
                    "(last_event_id=%d mcp_session_id=%s)",
                    exc,
                    delay,
                    self._state.last_sse_event_id,
                    self.mcp.session_id or "-",
                )
            else:
                if not stop_event.is_set():
                    _log.info(
                        "SSE wake stream closed; reconnecting in %.1fs "
                        "(last_event_id=%d mcp_session_id=%s)",
                        delay,
                        self._state.last_sse_event_id,
                        self.mcp.session_id or "-",
                    )
            if stop_event.is_set():
                return
            with suppress(TimeoutError):
                async with asyncio.timeout(delay):
                    _ = await stop_event.wait()
            delay = min(self.config.reconnect_max_s, delay * 2)

    async def _projection_loop(self, stop_event: asyncio.Event) -> None:
        while not stop_event.is_set():
            step_count = 0
            reply_count = 0
            try:
                step_count, reply_count = await self.project_once()
            except (httpx.HTTPError, McpRpcError, OSError) as exc:
                _log.warning("Transcript projection step failed: %s", exc)
            try:
                _ = await self.sync_runtime_state(force_resync=(step_count > 0 or reply_count > 0))
            except (httpx.HTTPError, McpRpcError, OSError, RuntimeError) as exc:
                _log.warning("Runtime state sync failed: %s", exc)
            self._wake_signal.clear()
            with suppress(TimeoutError):
                async with asyncio.timeout(self.config.poll_interval_s):
                    _ = await self._wake_signal.wait()

    async def run(self, stop_event: asyncio.Event | None = None) -> None:
        stopper = stop_event or asyncio.Event()
        _ = await self.bootstrap()
        _ = await self.drain_inbox_once()
        step_count, reply_count = await self.project_once()
        _ = await self.sync_runtime_state(force_resync=(step_count > 0 or reply_count > 0))
        try:
            async with asyncio.TaskGroup() as group:
                wake_task = group.create_task(self._wake_loop(stopper))
                proj_task = group.create_task(self._projection_loop(stopper))
                _ = await stopper.wait()
                self._wake_signal.set()
                _ = wake_task.cancel()
                _ = proj_task.cancel()
        finally:
            _log.info(
                "Shutting down external bridge (session_id=%s mcp_session_id=%s)",
                self.config.session_id,
                self.mcp.session_id or "-",
            )
            with suppress(McpRpcError, httpx.HTTPError, RuntimeError):
                await self.mcp.close_session()
