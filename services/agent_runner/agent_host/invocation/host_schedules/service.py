from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Coroutine, Mapping, Sequence
from contextlib import AbstractContextManager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Connection
from sqlite3 import Error as SQLiteError
from threading import Lock
from typing import Literal
from uuid import UUID

from pydantic import ValidationError

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.web.schedules import ScheduleLogsView, ScheduleRunView
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.health import RouteHandler
from base.daemon.schedules.host_definition import (
    read_host_schedule,
    set_host_schedule_enabled,
)
from base.daemon.schedules.host_read import set_schedule_read_enabled
from base.daemon.schedules.host_read_store import (
    ScheduleReadUnavailableError,
    read_recent_schedule_runs,
)
from base.daemon.schedules.occurrence import CustodyGate
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.wake.schedule_manager.host_local import (
    HostScheduleConfigurationError,
    HostScheduleRunner,
)

from .contracts import (
    HOST_SCHEDULES_DELETE_PATH,
    HOST_SCHEDULES_ITEM_PATH,
    HOST_SCHEDULES_LIST_PATH,
    HOST_SCHEDULES_LOGS_PATH,
    HOST_SCHEDULES_RUN_NOW_PATH,
    HOST_SCHEDULES_RUNS_PATH,
    HOST_SCHEDULES_START_PATH,
    HOST_SCHEDULES_STOP_PATH,
    JSON_MEDIA,
    ExternalScheduleBackend,
    HostScheduleAction,
    HostScheduleEntry,
    HostScheduleLogsQuery,
    HostSchedulePeerRequest,
    HostScheduleRunsQuery,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    RouteAnswer,
    ScheduleConflictError,
    ScheduleHostPort,
    dump_runs_json,
    format_run_view,
    json_reply,
    read_entries_from_conn,
    read_tail_lines,
    run_key_for,
)
from .peer import HostSchedulesPeer

_log = logging.getLogger(__name__)

type _AgentDbStamp = tuple[int, int, int, int]
type _AgentCacheKey = tuple[_AgentDbStamp, int | None]


def _agent_db_stamp(agent_state_dir: Path, agent: UUID) -> _AgentDbStamp | None:
    db = agent_state_dir / str(agent) / "agent.db"
    try:
        db_stat = db.stat()
    except OSError:
        return None
    try:
        wal_stat = db.with_name("agent.db-wal").stat()
        wal = (wal_stat.st_mtime_ns, wal_stat.st_size)
    except OSError:
        wal = (0, 0)
    return (db_stat.st_mtime_ns, db_stat.st_size, wal[0], wal[1])


@dataclass(frozen=True, slots=True)
class _BoundScope[ScopeKey: UUID | str]:
    host_port: ScheduleHostPort[ScopeKey]
    scope_key: ScopeKey
    scope: Literal["machine", "local_agent"]
    scope_agent: str | None
    alias: int | None

    def transaction(self, *, write: bool) -> AbstractContextManager[tuple[Connection, CustodyGate]]:
        return self.host_port.schedule_transaction(self.scope_key, write=write)

    def state_dir(self) -> Path:
        return self.host_port.schedule_state(self.scope_key)


@dataclass(frozen=True, slots=True)
class HostSchedulesService:
    node: str
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    writes: HostLocalWrites
    agents: Callable[[], Sequence[UUID]]
    agent_alias: Callable[[UUID], int | None]
    machine_host: ScheduleHostPort[str] | None = None
    machine_runner: HostScheduleRunner[str] | None = None
    machine_workspace: Path | None = None
    agent_runner: HostScheduleRunner[UUID] | None = None
    agent_workspaces: Mapping[UUID, Path] = field(default_factory=dict[UUID, Path])
    external: ExternalScheduleBackend | None = None
    peer: HostSchedulesPeer | None = None
    spawn_task: Callable[[Coroutine[object, object, None]], object] | None = None
    _agent_cache: dict[UUID, tuple[_AgentCacheKey, tuple[HostScheduleEntry, ...]]] = field(
        default_factory=dict, repr=False, compare=False
    )
    _cache_lock: Lock = field(default_factory=Lock, repr=False, compare=False)

    def with_peer(
        self, exchange: AgentMessagePeerExchange | None, endpoints: frozenset[str] = frozenset()
    ) -> HostSchedulesService:
        if exchange is None:
            return self
        peer = HostSchedulesPeer(
            node=self.node,
            endpoints=endpoints,
            exchange=exchange,
            handle_local=self.execute_local_peer,
        )
        return HostSchedulesService(
            node=self.node,
            read_trust=self.read_trust,
            clock=self.clock,
            writes=self.writes,
            agents=self.agents,
            agent_alias=self.agent_alias,
            machine_host=self.machine_host,
            machine_runner=self.machine_runner,
            machine_workspace=self.machine_workspace,
            agent_runner=self.agent_runner,
            agent_workspaces=self.agent_workspaces,
            external=self.external,
            peer=peer,
            spawn_task=self.spawn_task,
            _agent_cache=self._agent_cache,
            _cache_lock=self._cache_lock,
        )

    def routes(self) -> dict[tuple[str, str], RouteHandler]:
        return {
            ("POST", HOST_SCHEDULES_LIST_PATH): self.read_list,
            ("POST", HOST_SCHEDULES_ITEM_PATH): self._target_route("get", HostScheduleTarget),
            ("POST", HOST_SCHEDULES_START_PATH): self._target_route("start", HostScheduleTarget),
            ("POST", HOST_SCHEDULES_STOP_PATH): self._target_route("stop", HostScheduleTarget),
            ("POST", HOST_SCHEDULES_RUN_NOW_PATH): self._target_route(
                "run_now", HostScheduleTarget
            ),
            ("POST", HOST_SCHEDULES_DELETE_PATH): self._target_route("delete", HostScheduleTarget),
            ("POST", HOST_SCHEDULES_RUNS_PATH): self._runs_route,
            ("POST", HOST_SCHEDULES_LOGS_PATH): self._logs_route,
        }

    def _target_route(
        self, action: HostScheduleAction, model: type[HostScheduleTarget]
    ) -> RouteHandler:
        async def handle(raw: bytes) -> RouteAnswer:
            try:
                target = model.model_validate_json(raw)
            except ValidationError:
                return json_reply(400, {"error": "invalid schedule target"})
            return await self._dispatch(HostSchedulePeerRequest(action=action, target=target))

        return handle

    async def _runs_route(self, raw: bytes) -> RouteAnswer:
        try:
            query = HostScheduleRunsQuery.model_validate_json(raw)
        except ValidationError:
            return json_reply(400, {"error": "invalid schedule runs query"})
        target = HostScheduleTarget(
            host=query.host, scope=query.scope, id=query.id, scope_agent=query.scope_agent
        )
        return await self._dispatch(
            HostSchedulePeerRequest(action="runs", target=target, limit=query.limit)
        )

    async def _logs_route(self, raw: bytes) -> RouteAnswer:
        try:
            query = HostScheduleLogsQuery.model_validate_json(raw)
        except ValidationError:
            return json_reply(400, {"error": "invalid schedule logs query"})
        target = HostScheduleTarget(
            host=query.host, scope=query.scope, id=query.id, scope_agent=query.scope_agent
        )
        return await self._dispatch(
            HostSchedulePeerRequest(action="logs", target=target, lines=query.lines)
        )

    def _peer_names(self, trust: ClusterTrust) -> list[str]:
        return sorted(
            key.node_id
            for key in trust.revision.keys
            if key.node_id != self.node and key.node_id not in trust.revoked
        )

    async def read_list(self, raw: bytes) -> RouteAnswer:
        if raw != b"{}":
            return json_reply(400, {"error": "host schedules list takes no parameters"})
        try:
            trust = await asyncio.to_thread(self.read_trust)
        except (ValueError, NotCurrentHostError, SQLiteError):
            return json_reply(503, {"error": "host schedules are unavailable"})
        names = self._peer_names(trust)
        local_task = self._read_local_entries()
        if self.peer is None or not names:
            local_entries = await local_task
            unavailable = tuple(names) if self.peer is None else ()
            return json_reply(
                200,
                HostSchedulesSnapshot(
                    observed_at=self.clock(),
                    schedules=self._sorted(local_entries),
                    unavailable_nodes=unavailable,
                ),
            )
        peer_tasks = [self.peer.list_schedules(node) for node in names]
        local_entries, remote_results = await asyncio.gather(
            local_task, asyncio.gather(*peer_tasks)
        )
        combined = list(local_entries)
        unavailable_nodes: list[str] = []
        for node, remote in zip(names, remote_results, strict=True):
            if remote is None:
                unavailable_nodes.append(node)
            else:
                combined.extend(remote.schedules)
        return json_reply(
            200,
            HostSchedulesSnapshot(
                observed_at=self.clock(),
                schedules=self._sorted(combined),
                unavailable_nodes=tuple(sorted(unavailable_nodes)),
            ),
        )

    def _sorted(self, entries: Sequence[HostScheduleEntry]) -> tuple[HostScheduleEntry, ...]:
        return tuple(sorted(entries, key=lambda e: (e.host, e.scope, e.scope_agent or "", e.id)))

    async def execute_local_peer(self, request: HostSchedulePeerRequest) -> RouteAnswer:
        if request.action == "list":
            entries = await self._read_local_entries()
            return json_reply(
                200,
                HostSchedulesSnapshot(observed_at=self.clock(), schedules=self._sorted(entries)),
            )
        return await self._execute_local_target(request)

    async def _dispatch(self, request: HostSchedulePeerRequest) -> RouteAnswer:
        target = request.target
        if target is None or target.host == self.node:
            return await self._execute_local_target(request)
        try:
            trust = await asyncio.to_thread(self.read_trust)
        except (ValueError, NotCurrentHostError, SQLiteError):
            return json_reply(503, {"error": "host schedules are unavailable"})
        if target.host not in self._peer_names(trust):
            return json_reply(404, {"error": f"unknown schedule host {target.host!r}"})
        if self.peer is None:
            return json_reply(503, {"error": f"host {target.host!r} is unreachable"})
        return await self.peer.forward(target.host, request)

    async def _read_local_entries(self) -> list[HostScheduleEntry]:
        entries = await asyncio.to_thread(self._read_local_non_external)
        if self.external is not None:
            with suppress(SQLiteError, OSError):
                entries.extend(await self.external.list_entries())
        return entries

    def _read_local_non_external(self) -> list[HostScheduleEntry]:
        out: list[HostScheduleEntry] = []
        if self.machine_host is not None:
            with (
                suppress(OSError, SQLiteError, ValueError),
                self.machine_host.schedule_transaction(self.node, write=False) as (conn, custody),
            ):
                out.extend(
                    read_entries_from_conn(
                        conn,
                        host=self.node,
                        scope="machine",
                        scope_agent=None,
                        alias=None,
                        generation=custody.host_generation,
                        paused=custody.frozen,
                    )
                )
        out.extend(self._read_local_agent_entries())
        return out

    def _read_local_agent_entries(self) -> list[HostScheduleEntry]:
        active_agents = sorted(self.agents(), key=str)
        active_set = set(active_agents)
        state_dir = self.writes.node.agent_state_dir
        hits: dict[UUID, tuple[HostScheduleEntry, ...]] = {}
        misses: list[tuple[UUID, int | None, _AgentDbStamp]] = []
        agent_meta = [
            (agent_uuid, self.agent_alias(agent_uuid), _agent_db_stamp(state_dir, agent_uuid))
            for agent_uuid in active_agents
        ]
        with self._cache_lock:
            for stale in [uid for uid in self._agent_cache if uid not in active_set]:
                del self._agent_cache[stale]
            for agent_uuid, alias, stamp in agent_meta:
                if stamp is None:
                    _ = self._agent_cache.pop(agent_uuid, None)
                    continue
                cached = self._agent_cache.get(agent_uuid)
                if cached is not None and cached[0] == (stamp, alias):
                    hits[agent_uuid] = cached[1]
                else:
                    misses.append((agent_uuid, alias, stamp))
        for agent_uuid, alias, stamp in misses:
            try:
                with self.writes.schedule_transaction(agent_uuid, write=False) as (conn, custody):
                    entries = tuple(
                        read_entries_from_conn(
                            conn,
                            host=self.node,
                            scope="local_agent",
                            scope_agent=str(agent_uuid),
                            alias=alias,
                            generation=custody.host_generation,
                            paused=custody.frozen,
                        )
                    )
            except (NotCurrentHostError, SQLiteError, OSError):
                continue
            fresh_stamp = _agent_db_stamp(state_dir, agent_uuid) or stamp
            with self._cache_lock:
                self._agent_cache[agent_uuid] = ((fresh_stamp, alias), entries)
            hits[agent_uuid] = entries
        out: list[HostScheduleEntry] = []
        for agent_uuid in active_agents:
            if agent_uuid in hits:
                out.extend(hits[agent_uuid])
        return out

    def _scope_binding(self, target: HostScheduleTarget) -> _BoundScope[str] | _BoundScope[UUID]:
        if target.scope == "machine":
            if self.machine_host is None:
                raise LookupError("machine schedules are not configured on this host")
            return _BoundScope(self.machine_host, self.node, "machine", None, None)
        if target.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        return _BoundScope(
            self.writes,
            target.scope_agent,
            "local_agent",
            str(target.scope_agent),
            self.agent_alias(target.scope_agent),
        )

    async def _execute_local_target(self, request: HostSchedulePeerRequest) -> RouteAnswer:
        target = request.target
        if target is None:
            return json_reply(400, {"error": "schedule target is required"})
        try:
            return await self._run_target_action(
                request.action, target, request.limit, request.lines
            )
        except LookupError as exc:
            return json_reply(404, {"error": str(exc)})
        except (
            ScheduleConflictError,
            HostScheduleConfigurationError,
            ScheduleReadUnavailableError,
            ValueError,
        ) as exc:
            return json_reply(409, {"error": str(exc)})
        except (NotCurrentHostError, SQLiteError, OSError):
            return json_reply(503, {"error": "local schedule state is unavailable"})

    async def _run_target_action(
        self, action: HostScheduleAction, target: HostScheduleTarget, limit: int, lines: int
    ) -> RouteAnswer:
        if action == "delete" and target.scope != "external":
            raise ScheduleConflictError("Only external schedules can be deleted")
        if target.scope == "external":
            return await self._run_external_action(action, target.id)
        if action == "get":
            return json_reply(200, await asyncio.to_thread(self._read_one_local, target))
        if action in {"start", "stop"}:
            return json_reply(
                200,
                await asyncio.to_thread(self._toggle_local, target, enabled=(action == "start")),
            )
        if action == "run_now":
            return json_reply(200, await self._run_now_local(target))
        if action == "runs":
            runs = await asyncio.to_thread(self._read_local_runs, target, limit)
            return 200, dump_runs_json(runs), JSON_MEDIA
        if action == "logs":
            return json_reply(200, await asyncio.to_thread(self._read_local_logs, target, lines))
        raise ValueError(f"unsupported schedule action: {action}")

    async def _run_external_action(
        self, action: HostScheduleAction, schedule_id: int
    ) -> RouteAnswer:
        if self.external is None:
            raise LookupError(f"Unknown external schedule_id: {schedule_id}")
        if action == "get":
            entry = await self.external.get_entry(schedule_id)
            if entry is None:
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            return json_reply(200, entry)
        if action == "runs":
            if await self.external.get_entry(schedule_id) is None:
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            return 200, b"[]", JSON_MEDIA
        if action == "logs":
            if await self.external.get_entry(schedule_id) is None:
                raise LookupError(f"Unknown schedule_id: {schedule_id}")
            return json_reply(200, ScheduleLogsView(source="none", lines=[]))
        action_map: dict[HostScheduleAction, Literal["enable", "disable", "cancel", "run_now"]] = {
            "start": "enable",
            "stop": "disable",
            "delete": "cancel",
            "run_now": "run_now",
        }
        mapped = action_map.get(action)
        if mapped is None:
            raise ValueError(f"unsupported external schedule action: {action}")
        updated = await self.external.manage_entry(schedule_id, mapped)
        if action == "delete":
            return json_reply(200, {"status": "deleted"})
        return json_reply(200, updated)

    def _read_one_local(self, target: HostScheduleTarget) -> HostScheduleEntry:
        bound = self._scope_binding(target)
        with bound.transaction(write=False) as (conn, custody):
            entries = read_entries_from_conn(
                conn,
                host=self.node,
                scope=bound.scope,
                scope_agent=bound.scope_agent,
                alias=bound.alias,
                generation=custody.host_generation,
                paused=custody.frozen,
            )
            for entry in entries:
                if entry.id == target.id:
                    return entry
        raise LookupError(f"Unknown schedule_id: {target.id}")

    def _toggle_local(self, target: HostScheduleTarget, *, enabled: bool) -> HostScheduleEntry:
        bound = self._scope_binding(target)
        now = self.clock()
        with bound.transaction(write=True) as (conn, custody):
            if not custody.is_host:
                raise NotCurrentHostError("schedule host is not current")
            if custody.frozen:
                raise ScheduleConflictError("schedule host is frozen")
            definition = read_host_schedule(conn, target.id)
            if definition is None:
                raise LookupError(f"Unknown schedule_id: {target.id}")
            updated = set_host_schedule_enabled(conn, definition, enabled=enabled, now=now)
            set_schedule_read_enabled(conn, definition, updated, custody.host_generation, now=now)
            for entry in read_entries_from_conn(
                conn,
                host=self.node,
                scope=bound.scope,
                scope_agent=bound.scope_agent,
                alias=bound.alias,
                generation=custody.host_generation,
                paused=custody.frozen,
            ):
                if entry.id == target.id:
                    return entry
        raise LookupError(f"Unknown schedule_id: {target.id}")

    async def _run_now_scope[ScopeKey: str | UUID](
        self,
        runner: HostScheduleRunner[ScopeKey] | None,
        scope_key: ScopeKey,
        workspace: Path | None,
        schedule_id: int,
        not_enabled_msg: str,
    ) -> None:
        if runner is None or workspace is None:
            raise ScheduleConflictError(not_enabled_msg)
        definition, key, request = await asyncio.to_thread(
            runner.prepare_run_now, scope_key, workspace, schedule_id
        )

        async def _exec() -> None:
            try:
                _ = await asyncio.to_thread(
                    runner.execute_run_now, scope_key, definition, key, request
                )
            except Exception as exc:
                _log.warning("Background schedule run_now failed: %s", exc)

        if request is None or self.spawn_task is None:
            await _exec()
            return
        _ = self.spawn_task(_exec())

    async def _run_now_local(self, target: HostScheduleTarget) -> HostScheduleEntry:
        if target.scope == "machine":
            await self._run_now_scope(
                self.machine_runner,
                self.node,
                self.machine_workspace,
                target.id,
                "machine schedule execution is not enabled on this host",
            )
        else:
            if target.scope_agent is None:
                raise ValueError("local_agent schedules require scope_agent")
            await self._run_now_scope(
                self.agent_runner,
                target.scope_agent,
                self.agent_workspaces.get(target.scope_agent),
                target.id,
                "local agent schedules are not enabled for this agent",
            )
        return await asyncio.to_thread(self._read_one_local, target)

    def _read_local_runs(
        self, target: HostScheduleTarget, limit: int
    ) -> tuple[ScheduleRunView, ...]:
        bound = self._scope_binding(target)
        with bound.transaction(write=False) as (conn, _custody):
            if read_host_schedule(conn, target.id) is None:
                raise LookupError(f"Unknown schedule_id: {target.id}")
            runs = read_recent_schedule_runs(conn, target.id, limit=limit)
        return tuple(format_run_view(bound.scope_key, run, alias=bound.alias) for run in runs)

    def _read_local_logs(self, target: HostScheduleTarget, lines: int) -> ScheduleLogsView:
        bound = self._scope_binding(target)
        with bound.transaction(write=False) as (conn, _custody):
            if read_host_schedule(conn, target.id) is None:
                raise LookupError(f"Unknown schedule_id: {target.id}")
            recent = read_recent_schedule_runs(conn, target.id, limit=1)
        if not recent:
            return ScheduleLogsView(source="none", lines=[])
        run = recent[0]
        run_key = run_key_for(bound.scope_key, run.schedule_id, run.nominal_fire_at, run.generation)
        log_path = bound.state_dir() / run_key / "latest.log"
        try:
            tail = read_tail_lines(log_path, lines=lines)
        except FileNotFoundError:
            return ScheduleLogsView(source="none", lines=[])
        return ScheduleLogsView(source="latest", lines=tail)
