# meiva:note
# Cross-host read-only fleet activity query across the cluster. Reuses `ask_all` with a shared
# `FleetActivityPeerEnvelope` carrying `since_by_host` so every peer evaluates its own half-open
# UTC window `(since, effective_until]` locally and always advances its own watermark.

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from uuid import UUID

from pydantic import ValidationError, model_validator

from mmhr.browser_http.contracts.fleet_activity import (
    FLEET_ACTIVITY_PEER_PATH,
    ActivityTotals,
    AgentActivitySummary,
    FailedTurnSample,
    FleetActivityPeerEnvelope,
    FleetActivityQuery,
    FleetActivitySnapshot,
    HostActivityMetrics,
    UserMessageRecord,
)
from mmhr.domain.inbox.fleet_activity import read_local_fleet_activity
from mmhr.fleet.agents.agent_message_http import AgentMessagePeerExchange
from mmhr.fleet.ask import ask_all
from mmhr.host.net.peer_exchange import PeerErrorReply
from mmhr.host.net.read_snapshot import PeerRead

_JSON = "application/json"
_PEER_REQUEST_LIMIT = 65_536
_PEER_REPLY_LIMIT = 16 << 20

type JSONAnswer = tuple[int, bytes, str]


@dataclass(frozen=True, slots=True)
class LocalActivityArgs:
    since: datetime | None
    exclude_agents: frozenset[UUID]
    include_messages: bool
    limit_per_host: int
    top_agents_limit: int
    failed_turns_limit: int
    include_peer_activity: bool = False
    peer_exclude_agent: UUID | int | None = None


type LocalFleetActivityFn = Callable[
    [LocalActivityArgs], Coroutine[object, object, FleetActivitySnapshot]
]


class PeerFleetActivitySnapshot(FleetActivitySnapshot):
    node: str

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if (
            self.unavailable_hosts
            or any(entry.host != self.node for entry in self.messages)
            or any(entry.host != self.node for entry in self.top_agents)
            or any(entry.host != self.node for entry in self.failed_turn_samples)
            or self.peer_activity.keys() - {self.node}
            or any(
                facts.until != self.host_watermarks.get(self.node)
                for facts in self.peer_activity.values()
            )
            or set(self.metrics_by_host.keys()) != {self.node}
            or set(self.host_watermarks.keys()) != {self.node}
        ):
            raise ValueError("Fleet activity reply contains nonlocal data")
        return self


def _error_reply(status: int, message: str) -> JSONAnswer:
    return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON


def _no_alias(_agent: UUID) -> int | None:
    return None


def _no_label(_agent: UUID) -> str | None:
    return None


def _sum_totals(metrics: dict[str, HostActivityMetrics]) -> ActivityTotals:
    return ActivityTotals(
        user_messages=sum(m.user_messages for m in metrics.values()),
        spawned_agents=sum(m.spawned_agents for m in metrics.values()),
        turns=sum(m.turns for m in metrics.values()),
        failed_turns=sum(m.failed_turns for m in metrics.values()),
        active_work_seconds=round(sum(m.active_work_seconds for m in metrics.values()), 3),
        model_calls=sum(m.model_calls for m in metrics.values()),
        tokens_in=sum(m.tokens_in for m in metrics.values()),
        tokens_out=sum(m.tokens_out for m in metrics.values()),
        tokens_reasoning=sum(m.tokens_reasoning for m in metrics.values()),
        cache_read=sum(m.cache_read for m in metrics.values()),
        cost_usd=round(sum(m.cost_usd for m in metrics.values()), 6),
    )


def build_local_fleet_activity_reader(
    host: str,
    agent_state_dir: Path,
    *,
    host_db_path: Path | None = None,
    clock: Callable[[], datetime],
    alias_for: Callable[[UUID], int | None] = _no_alias,
    birth_label: Callable[[UUID], str | None] = _no_label,
    timeout_s: float = 2.0,
) -> LocalFleetActivityFn:
    """Wrap the single-pass local scanner into an async `FleetActivitySnapshot` reader."""

    def read_sync(args: LocalActivityArgs) -> FleetActivitySnapshot:
        observed_at = clock().astimezone(UTC).replace(microsecond=0)
        local = read_local_fleet_activity(
            agent_state_dir,
            host_db_path=host_db_path,
            since=args.since,
            observed_at=observed_at,
            exclude_agents=args.exclude_agents,
            include_messages=args.include_messages,
            limit_per_host=args.limit_per_host,
            top_agents_limit=args.top_agents_limit,
            failed_turns_limit=args.failed_turns_limit,
            timeout_s=timeout_s,
            birth_label=birth_label,
            include_peer_activity=args.include_peer_activity,
            peer_exclude_agent=args.peer_exclude_agent,
            alias_for=alias_for,
        )
        metrics = HostActivityMetrics(
            user_messages=local.metrics.user_messages,
            spawned_agents=local.metrics.spawned_agents,
            turns=local.metrics.turns,
            failed_turns=local.metrics.failed_turns,
            active_work_seconds=local.metrics.active_work_seconds,
            model_calls=local.metrics.model_calls,
            tokens_in=local.metrics.tokens_in,
            tokens_out=local.metrics.tokens_out,
            tokens_reasoning=local.metrics.tokens_reasoning,
            cache_read=local.metrics.cache_read,
            cost_usd=local.metrics.cost_usd,
            messages_truncated=local.metrics.messages_truncated,
        )
        messages = tuple(
            UserMessageRecord(
                host=host,
                agent=item.agent,
                alias=alias_for(item.agent),
                label=item.label,
                inbox_id=item.inbox_id,
                kind=item.kind,
                principal=item.principal,
                operation_key=item.operation_key,
                received_at=item.received_at,
                text=item.text,
                after_inline_question=item.after_inline_question,
            )
            for item in local.messages
        )
        top_agents = tuple(
            AgentActivitySummary(
                host=host,
                agent=item.agent,
                alias=alias_for(item.agent),
                label=item.label,
                user_messages=item.user_messages,
                turns=item.turns,
                failed_turns=item.failed_turns,
                active_work_seconds=item.active_work_seconds,
                model_calls=item.model_calls,
                tokens_in=item.tokens_in,
                tokens_out=item.tokens_out,
                cache_read=item.cache_read,
                cost_usd=item.cost_usd,
            )
            for item in local.top_agents
        )
        samples = tuple(
            FailedTurnSample(
                host=host,
                agent=item.agent,
                alias=alias_for(item.agent),
                label=item.label,
                turn_key=item.turn_key,
                status=item.status,
                started_at=item.started_at,
                ended_at=item.ended_at,
            )
            for item in local.failed_turns
        )
        metrics_by_host = {host: metrics}
        return FleetActivitySnapshot(
            observed_at=observed_at,
            messages=messages,
            metrics_by_host=metrics_by_host,
            totals=_sum_totals(metrics_by_host),
            top_agents=top_agents,
            failed_turn_samples=samples,
            host_watermarks={host: local.effective_until},
            unavailable_hosts=(),
            peer_activity={host: local.peer_activity} if local.peer_activity is not None else {},
        )

    async def read_async(args: LocalActivityArgs) -> FleetActivitySnapshot:
        return await asyncio.to_thread(read_sync, args)

    return read_async


@dataclass(frozen=True, slots=True)
class FleetActivityPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange | None
    read_local: LocalFleetActivityFn
    clock: Callable[[], datetime]

    def route_spec(
        self,
    ) -> tuple[str, Callable[[bytes], Coroutine[object, object, JSONAnswer]], int]:
        return FLEET_ACTIVITY_PEER_PATH, self.receive, _PEER_REQUEST_LIMIT

    async def receive(self, raw: bytes) -> JSONAnswer:
        if len(raw) > _PEER_REQUEST_LIMIT:
            return _error_reply(413, "fleet activity request exceeds its limit")
        try:
            request = FleetActivityPeerEnvelope.model_validate_json(raw)
        except ValidationError:
            return _error_reply(400, "invalid fleet activity peer request")
        if request.sender_host == self.node or request.sender_host not in self.endpoints:
            return _error_reply(403, "fleet activity sender is not another known host")
        try:
            local = await self.read_local(
                LocalActivityArgs(
                    since=request.since_for(self.node),
                    exclude_agents=frozenset(request.exclude_agents),
                    include_messages=request.include_messages,
                    limit_per_host=request.limit_per_host,
                    top_agents_limit=request.top_agents_limit,
                    failed_turns_limit=request.failed_turns_limit,
                    include_peer_activity=request.include_peer_activity,
                    peer_exclude_agent=request.peer_exclude_agent,
                )
            )
        except (OSError, ValueError, RuntimeError):
            return _error_reply(503, "fleet activity is unavailable")
        response = PeerFleetActivitySnapshot(
            node=self.node,
            observed_at=local.observed_at,
            messages=local.messages,
            metrics_by_host=local.metrics_by_host,
            totals=local.totals,
            top_agents=local.top_agents,
            failed_turn_samples=local.failed_turn_samples,
            host_watermarks=local.host_watermarks,
            unavailable_hosts=(),
            peer_activity=local.peer_activity if request.include_peer_activity else {},
        )
        reply = response.model_dump_json().encode()
        if len(reply) > _PEER_REPLY_LIMIT and response.peer_activity:
            # A diagnostics-heavy response still carries the normal fleet counters and cursor.
            reply = response.model_copy(update={"peer_activity": {}}).model_dump_json().encode()
        if len(reply) > _PEER_REPLY_LIMIT:
            return _error_reply(503, "fleet activity reply exceeds the reply limit")
        return 200, reply, _JSON

    async def query_cluster(self, query: FleetActivityQuery) -> FleetActivitySnapshot:
        peer_hosts = self.endpoints - {self.node}
        local_task = self.read_local(
            LocalActivityArgs(
                since=query.since_for(self.node),
                exclude_agents=frozenset(query.exclude_agents),
                include_messages=query.include_messages,
                limit_per_host=query.limit_per_host,
                top_agents_limit=query.top_agents_limit,
                failed_turns_limit=query.failed_turns_limit,
                include_peer_activity=query.include_peer_activity,
                peer_exclude_agent=query.peer_exclude_agent,
            )
        )
        if peer_hosts:
            payload = (
                FleetActivityPeerEnvelope(
                    since=query.since,
                    since_by_host=query.since_by_host,
                    exclude_agents=query.exclude_agents,
                    include_messages=query.include_messages,
                    limit_per_host=query.limit_per_host,
                    top_agents_limit=query.top_agents_limit,
                    failed_turns_limit=query.failed_turns_limit,
                    include_peer_activity=query.include_peer_activity,
                    peer_exclude_agent=query.peer_exclude_agent,
                    sender_host=self.node,
                )
                .model_dump_json()
                .encode()
            )
            peer_task: Coroutine[object, object, PeerRead[PeerFleetActivitySnapshot]] = ask_all(
                self.exchange,
                peer_hosts,
                FLEET_ACTIVITY_PEER_PATH,
                payload,
                PeerFleetActivitySnapshot.model_validate_json,
                limit=_PEER_REPLY_LIMIT,
            )
            local, peer_read = await asyncio.gather(local_task, peer_task)
        else:
            local = await local_task
            peer_read = PeerRead[PeerFleetActivitySnapshot]({}, ())

        messages = list(local.messages) if query.include_messages else []
        metrics_by_host: dict[str, HostActivityMetrics] = dict(local.metrics_by_host)
        watermarks: dict[str, datetime] = dict(local.host_watermarks)
        top_agents = list(local.top_agents)
        samples = list(local.failed_turn_samples)
        peer_activity = dict(local.peer_activity) if query.include_peer_activity else {}
        for host, snapshot in peer_read.replies.items():
            if query.include_messages:
                messages.extend(snapshot.messages)
            metrics_by_host[host] = snapshot.metrics_by_host[host]
            watermarks[host] = snapshot.host_watermarks[host]
            top_agents.extend(snapshot.top_agents)
            samples.extend(snapshot.failed_turn_samples)
            if query.include_peer_activity:
                peer_activity.update(snapshot.peer_activity)

        messages.sort(
            key=lambda item: (item.received_at, item.host, str(item.agent), item.inbox_id)
        )
        top_agents.sort(
            key=lambda item: (
                -item.cost_usd,
                -item.failed_turns,
                -item.turns,
                -item.active_work_seconds,
                item.host,
                str(item.agent),
            )
        )
        samples.sort(
            key=lambda item: (item.ended_at, item.host, str(item.agent), item.turn_key),
            reverse=True,
        )
        ordered_metrics = dict(sorted(metrics_by_host.items()))
        return FleetActivitySnapshot(
            observed_at=self.clock().astimezone(UTC).replace(microsecond=0),
            messages=tuple(messages),
            metrics_by_host=ordered_metrics,
            totals=_sum_totals(ordered_metrics),
            top_agents=tuple(top_agents[: query.top_agents_limit]),
            failed_turn_samples=tuple(samples[: query.failed_turns_limit]),
            host_watermarks=dict(sorted(watermarks.items())),
            unavailable_hosts=peer_read.unavailable_hosts,
            peer_activity=dict(sorted(peer_activity.items())),
        )

    async def query_json(self, query: FleetActivityQuery) -> JSONAnswer:
        snapshot = await self.query_cluster(query)
        return 200, snapshot.model_dump_json().encode(), _JSON
