from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from sqlite3 import Error as SQLiteError
from threading import Lock
from uuid import UUID

from pydantic import ValidationError

from base.agents.inbox.host_write import NotCurrentHostError
from base.api_contracts.web.schedules import ScheduleLogsView, ScheduleRunView
from base.cluster.authority.peer_contract.trust import ClusterTrust
from base.daemon.health import RouteHandler
from services.agent_runner.agent_host.invocation.agent_message_http import AgentMessagePeerExchange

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
    HostScheduleAction,
    HostScheduleEntry,
    HostScheduleLogsQuery,
    HostSchedulePeerRequest,
    HostScheduleRunsQuery,
    HostScheduleScopeIssue,
    HostSchedulesSnapshot,
    HostScheduleTarget,
    RouteAnswer,
    ScheduleConflictError,
    creator_uuid_of,
    dump_runs_json,
    entry_of,
    json_reply,
    read_tail_lines,
    run_view_of,
)
from .engine import LOG_FILE, HostScheduleEngine, ScheduleScope
from .peer import HostSchedulesPeer
from .store import ScheduleRow

_log = logging.getLogger(__name__)

type _AgentDbStamp = tuple[int, int, int, int]
type ImportFailures = Callable[[], Sequence[tuple[UUID, str]]]
# By target: the count and, once dead-lettered, the reason (None while the outbox retries).
type Undelivered = Callable[[ScheduleScope], Sequence[tuple[UUID, int, str | None]]]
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


def _no_import_failures() -> Sequence[tuple[UUID, str]]:
    return ()


def _nothing_undelivered(_scope: ScheduleScope) -> Sequence[tuple[UUID, int, str | None]]:
    return ()


@dataclass(slots=True)
class _Local:
    entries: list[HostScheduleEntry] = field(default_factory=list[HostScheduleEntry])
    issues: list[HostScheduleScopeIssue] = field(default_factory=list[HostScheduleScopeIssue])


# meiva:note
# The CLI and web front end of the schedule engine: the host's own schedules (scope `machine`),
# the schedules of the agents it runs (`local_agent`), and a target on another member forwarded
# over the peer exchange. Every change goes to `HostScheduleEngine`, the only writer. The scope
# `external` no longer exists on a host; a target naming it is unknown. A scope whose schedules
# cannot be listed (an `agent.db` the first start could not import, or one unreadable now) is
# listed as an issue with its reason, never left out silently.
@dataclass(frozen=True, slots=True)
class HostSchedulesService:
    node: str
    read_trust: Callable[[], ClusterTrust]
    clock: Callable[[], datetime]
    engine: HostScheduleEngine
    agent_state_dir: Path
    work_root: Path
    agents: Callable[[], Sequence[UUID]]
    agent_alias: Callable[[UUID], int | None]
    peer: HostSchedulesPeer | None = None
    import_failures: ImportFailures = _no_import_failures
    undelivered: Undelivered = _nothing_undelivered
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
            engine=self.engine,
            agent_state_dir=self.agent_state_dir,
            work_root=self.work_root,
            agents=self.agents,
            agent_alias=self.agent_alias,
            peer=peer,
            import_failures=self.import_failures,
            undelivered=self.undelivered,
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
            local = await local_task
            unavailable = tuple(names) if self.peer is None else ()
            return json_reply(200, self._snapshot(local, unavailable))
        peer_tasks = [self.peer.list_schedules(node) for node in names]
        local, remote_results = await asyncio.gather(local_task, asyncio.gather(*peer_tasks))
        unavailable_nodes: list[str] = []
        for node, remote in zip(names, remote_results, strict=True):
            if remote is None:
                unavailable_nodes.append(node)
            else:
                local.entries.extend(remote.schedules)
                local.issues.extend(remote.unavailable_scopes)
        return json_reply(200, self._snapshot(local, tuple(sorted(unavailable_nodes))))

    def _snapshot(self, local: _Local, unavailable: tuple[str, ...]) -> HostSchedulesSnapshot:
        return HostSchedulesSnapshot(
            observed_at=self.clock(),
            schedules=self._sorted(local.entries),
            unavailable_nodes=unavailable,
            unavailable_scopes=tuple(
                sorted(local.issues, key=lambda i: (i.host, i.scope, i.scope_agent or ""))
            ),
        )

    def _sorted(self, entries: Sequence[HostScheduleEntry]) -> tuple[HostScheduleEntry, ...]:
        return tuple(sorted(entries, key=lambda e: (e.host, e.scope, e.scope_agent or "", e.id)))

    async def execute_local_peer(self, request: HostSchedulePeerRequest) -> RouteAnswer:
        if request.action == "list":
            return json_reply(200, self._snapshot(await self._read_local_entries(), ()))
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

    async def _read_local_entries(self) -> _Local:
        return await asyncio.to_thread(self._read_local)

    def _read_local(self) -> _Local:
        local = _Local()
        try:
            local.entries.extend(self._entries(None, None))
            failures = tuple(self.import_failures())
            waiting = tuple(self.undelivered(None))
        except (SQLiteError, OSError, NotCurrentHostError) as exc:
            _log.warning("Node schedules are unreadable: %s", exc)
            local.issues.append(self._issue(None, f"node schedules are unreadable: {exc}"))
            failures, waiting = (), ()
        if waiting:
            local.issues.append(self._issue(None, self._undelivered_reason(None, waiting)))
        for agent, error in failures:
            reason = f"legacy schedules not imported: {error}; repair agent.db and restart the host"
            local.issues.append(self._issue(agent, reason))
        self._read_local_agent_entries(local)
        self._read_agent_outboxes(local)
        return local

    # meiva:note
    # Messages an outbox has not delivered: still retried (a target host down or unreachable),
    # or dead-lettered (no host and no external agent has the target). The node outbox holds
    # node schedules' messages; each local agent's outbox its schedules' and its own sends.
    # Listed so a message that never arrives is not silent.
    def _undelivered_reason(
        self, scope: ScheduleScope, waiting: Sequence[tuple[UUID, int, str | None]]
    ) -> str:
        sender = "node" if scope is None else "agent"
        retried = [self._count(target, count) for target, count, failure in waiting if not failure]
        failed = [
            f"{self._count(target, count)} ({failure})"
            for target, count, failure in waiting
            if failure
        ]
        reasons: list[str] = []
        if retried:
            reasons.append(
                f"{sender} messages not delivered yet (the {sender} outbox retries): "
                + ", ".join(retried)
            )
        if failed:
            reasons.append(
                f"{sender} messages dead-lettered (delete the agent_message_dead_letter row "
                "once handled): " + ", ".join(failed)
            )
        return "; ".join(reasons)

    def _count(self, target: UUID, count: int) -> str:
        return f"{count} to agent {self.agent_alias(target) or target}"

    def _read_agent_outboxes(self, local: _Local) -> None:
        for agent in sorted(self.agents(), key=str):
            if _agent_db_stamp(self.agent_state_dir, agent) is None:
                continue
            try:
                waiting = tuple(self.undelivered(agent))
            except (NotCurrentHostError, SQLiteError, OSError) as exc:
                _log.warning("The outbox of agent %s is unreadable: %s", agent, exc)
                local.issues.append(self._issue(agent, f"outbox is unreadable: {exc}"))
                continue
            if waiting:
                local.issues.append(self._issue(agent, self._undelivered_reason(agent, waiting)))

    def _issue(self, scope: ScheduleScope, reason: str) -> HostScheduleScopeIssue:
        if scope is None:
            return HostScheduleScopeIssue(host=self.node, scope="machine", reason=reason)
        return HostScheduleScopeIssue(
            host=self.node,
            scope="local_agent",
            scope_agent=str(scope),
            agent_id=self.agent_alias(scope),
            reason=reason,
        )

    def _entries(self, scope: ScheduleScope, alias: int | None) -> tuple[HostScheduleEntry, ...]:
        rows, running = self.engine.snapshot(scope)
        paused = self.engine.paused(scope)
        scope_agent = None if scope is None else str(scope)
        return tuple(
            entry_of(
                row,
                host=self.node,
                scope_agent=scope_agent,
                alias=alias,
                creator_alias=self._creator_alias(row),
                running=row.id in running,
                paused=paused,
            )
            for row in rows
        )

    def _creator_alias(self, row: ScheduleRow) -> int | None:
        creator = creator_uuid_of(row)
        if creator is None or not row.created_by or not row.created_by.startswith("agent:"):
            return None
        try:
            return self.agent_alias(UUID(creator))
        except ValueError:
            return None

    def _read_local_agent_entries(self, local: _Local) -> None:
        active_agents = sorted(self.agents(), key=str)
        active_set = set(active_agents)
        hits: dict[UUID, tuple[HostScheduleEntry, ...]] = {}
        misses: list[tuple[UUID, int | None, _AgentDbStamp]] = []
        agent_meta = [
            (
                agent_uuid,
                self.agent_alias(agent_uuid),
                _agent_db_stamp(self.agent_state_dir, agent_uuid),
            )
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
                entries = self._entries(agent_uuid, alias)
            except (NotCurrentHostError, SQLiteError, OSError) as exc:
                _log.warning("Schedules of agent %s are unreadable: %s", agent_uuid, exc)
                local.issues.append(self._issue(agent_uuid, f"schedules are unreadable: {exc}"))
                continue
            fresh_stamp = _agent_db_stamp(self.agent_state_dir, agent_uuid) or stamp
            with self._cache_lock:
                self._agent_cache[agent_uuid] = ((fresh_stamp, alias), entries)
            hits[agent_uuid] = entries
        for agent_uuid in active_agents:
            if agent_uuid in hits:
                local.entries.extend(hits[agent_uuid])

    @staticmethod
    def _scope(target: HostScheduleTarget) -> ScheduleScope:
        if target.scope == "machine":
            return None
        if target.scope_agent is None:
            raise ValueError("local_agent schedules require scope_agent")
        return target.scope_agent

    def _alias_of(self, scope: ScheduleScope) -> int | None:
        return None if scope is None else self.agent_alias(scope)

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
        except (ScheduleConflictError, ValueError) as exc:
            return json_reply(409, {"error": str(exc)})
        except (NotCurrentHostError, SQLiteError, OSError):
            return json_reply(503, {"error": "local schedule state is unavailable"})

    async def _run_target_action(
        self, action: HostScheduleAction, target: HostScheduleTarget, limit: int, lines: int
    ) -> RouteAnswer:
        scope = self._scope(target)
        if action == "get":
            return json_reply(200, await asyncio.to_thread(self._entry, scope, target.id))
        if action in {"start", "stop"}:
            return json_reply(
                200,
                await asyncio.to_thread(self._toggle, scope, target.id, enabled=action == "start"),
            )
        if action == "run_now":
            _ = await asyncio.to_thread(self.engine.run_now, scope, target.id)
            return json_reply(200, await asyncio.to_thread(self._entry, scope, target.id))
        if action == "delete":
            await asyncio.to_thread(self.engine.delete, scope, target.id)
            return json_reply(200, {"status": "deleted"})
        if action == "runs":
            return (
                200,
                dump_runs_json(await asyncio.to_thread(self._runs, scope, target.id, limit)),
                JSON_MEDIA,
            )
        if action == "logs":
            return json_reply(200, await asyncio.to_thread(self._logs, scope, target.id, lines))
        raise ValueError(f"unsupported schedule action: {action}")

    def _entry(self, scope: ScheduleScope, schedule_id: int) -> HostScheduleEntry:
        for entry in self._entries(scope, self._alias_of(scope)):
            if entry.id == schedule_id:
                return entry
        raise LookupError(f"Unknown schedule_id: {schedule_id}")

    def _toggle(
        self, scope: ScheduleScope, schedule_id: int, *, enabled: bool
    ) -> HostScheduleEntry:
        _ = self.engine.set_enabled(scope, schedule_id, enabled=enabled)
        return self._entry(scope, schedule_id)

    def _runs(
        self, scope: ScheduleScope, schedule_id: int, limit: int
    ) -> tuple[ScheduleRunView, ...]:
        _ = self.engine.read(scope, schedule_id)
        if scope is not None:
            return ()
        return tuple(
            run_view_of(run, alias=None) for run in self.engine.runs(schedule_id, limit=limit)
        )

    def _logs(self, scope: ScheduleScope, schedule_id: int, lines: int) -> ScheduleLogsView:
        _ = self.engine.read(scope, schedule_id)
        if scope is not None:
            return ScheduleLogsView(source="none", lines=[])
        try:
            tail = read_tail_lines(self.work_root / str(schedule_id) / LOG_FILE, lines=lines)
        except FileNotFoundError:
            return ScheduleLogsView(source="none", lines=[])
        return ScheduleLogsView(source="latest", lines=tail)
