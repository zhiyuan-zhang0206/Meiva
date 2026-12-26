# meiva:note
# Cross-host read-only query of user messages (`user` and `question_answer`) across the fleet.
# Reuses `ask_all` with a shared `UserMessagesPeerEnvelope` carrying `since_by_host` so every peer
# evaluates its own cursor locally and reports its own watermark.

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Self
from uuid import UUID

from pydantic import ValidationError, model_validator

from meiva_meta_harness.browser_http.contracts.user_messages import (
    USER_MESSAGES_PEER_PATH,
    UserMessageRecord,
    UserMessagesPeerEnvelope,
    UserMessagesQuery,
    UserMessagesSnapshot,
)
from meiva_meta_harness.domain.inbox.user_messages import read_local_user_messages
from meiva_meta_harness.fleet.agents.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.fleet.ask import ask_all
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply
from meiva_meta_harness.host.net.read_snapshot import PeerRead

_JSON = "application/json"
_PEER_REQUEST_LIMIT = 65_536
_PEER_REPLY_LIMIT = 16 << 20

type JSONAnswer = tuple[int, bytes, str]
type LocalUserMessagesFn = Callable[
    [datetime | None, int], Coroutine[object, object, UserMessagesSnapshot]
]


class PeerUserMessagesSnapshot(UserMessagesSnapshot):
    node: str

    @model_validator(mode="after")
    def local_only(self) -> Self:
        if (
            self.unavailable_hosts
            or any(entry.host != self.node for entry in self.messages)
            or set(self.host_watermarks.keys()) != {self.node}
        ):
            raise ValueError("User messages reply contains nonlocal data")
        return self


def _error_reply(status: int, message: str) -> JSONAnswer:
    return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON


def _no_alias(_agent: UUID) -> int | None:
    return None


def _no_label(_agent: UUID) -> str | None:
    return None


def build_local_user_messages_reader(
    node: str,
    agent_state_dir: Path,
    *,
    clock: Callable[[], datetime],
    alias_for: Callable[[UUID], int | None] = _no_alias,
    birth_label: Callable[[UUID], str | None] = _no_label,
    timeout_s: float = 2.0,
) -> LocalUserMessagesFn:
    """Wrap the local read-only `agent.db` scanner into an async snapshot reader."""

    def read_sync(since: datetime | None, limit: int) -> UserMessagesSnapshot:
        local = read_local_user_messages(
            agent_state_dir,
            since=since,
            limit=limit,
            timeout_s=timeout_s,
            birth_label=birth_label,
        )
        observed_at = clock().astimezone(UTC)
        records = tuple(
            UserMessageRecord(
                host=node,
                agent=item.agent,
                alias=alias_for(item.agent),
                label=item.label,
                inbox_id=item.inbox_id,
                kind=item.kind,
                principal=item.principal,
                operation_key=item.operation_key,
                received_at=item.received_at,
                text=item.text,
            )
            for item in local.messages
        )
        return UserMessagesSnapshot(
            observed_at=observed_at,
            messages=records,
            host_watermarks={node: local.watermark},
            unavailable_hosts=(),
        )

    async def read_async(since: datetime | None, limit: int) -> UserMessagesSnapshot:
        return await asyncio.to_thread(read_sync, since, limit)

    return read_async


@dataclass(frozen=True, slots=True)
class UserMessagesPeer:
    node: str
    endpoints: frozenset[str]
    exchange: AgentMessagePeerExchange | None
    read_local: LocalUserMessagesFn
    clock: Callable[[], datetime]

    def route_spec(
        self,
    ) -> tuple[str, Callable[[bytes], Coroutine[object, object, JSONAnswer]], int]:
        return USER_MESSAGES_PEER_PATH, self.receive, _PEER_REQUEST_LIMIT

    async def receive(self, raw: bytes) -> JSONAnswer:
        if len(raw) > _PEER_REQUEST_LIMIT:
            return _error_reply(413, "user messages request exceeds its limit")
        try:
            request = UserMessagesPeerEnvelope.model_validate_json(raw)
        except ValidationError:
            return _error_reply(400, "invalid user messages peer request")
        if request.sender_host == self.node or request.sender_host not in self.endpoints:
            return _error_reply(403, "user messages sender is not another known host")
        try:
            local = await self.read_local(request.since_for(self.node), request.limit)
        except (OSError, ValueError, RuntimeError):
            return _error_reply(503, "user messages are unavailable")
        reply = (
            PeerUserMessagesSnapshot(
                node=self.node,
                observed_at=local.observed_at,
                messages=local.messages,
                host_watermarks=local.host_watermarks,
                unavailable_hosts=(),
            )
            .model_dump_json()
            .encode()
        )
        if len(reply) > _PEER_REPLY_LIMIT:
            return _error_reply(503, "user messages reply exceeds the reply limit")
        return 200, reply, _JSON

    async def query_cluster(self, query: UserMessagesQuery) -> UserMessagesSnapshot:
        peer_hosts = self.endpoints - {self.node}
        local_task = self.read_local(query.since_for(self.node), query.limit_per_host)
        if peer_hosts:
            payload = (
                UserMessagesPeerEnvelope(
                    since=query.since,
                    since_by_host=query.since_by_host,
                    limit=query.limit_per_host,
                    sender_host=self.node,
                )
                .model_dump_json()
                .encode()
            )
            peer_task: Coroutine[object, object, PeerRead[PeerUserMessagesSnapshot]] = ask_all(
                self.exchange,
                peer_hosts,
                USER_MESSAGES_PEER_PATH,
                payload,
                PeerUserMessagesSnapshot.model_validate_json,
                limit=_PEER_REPLY_LIMIT,
            )
            local, peer_read = await asyncio.gather(local_task, peer_task)
        else:
            local = await local_task
            peer_read = PeerRead[PeerUserMessagesSnapshot]({}, ())

        messages = list(local.messages)
        watermarks: dict[str, datetime | None] = dict(local.host_watermarks)
        for host, snapshot in peer_read.replies.items():
            messages.extend(snapshot.messages)
            watermarks[host] = snapshot.host_watermarks.get(host)
        messages.sort(
            key=lambda item: (item.received_at, item.host, str(item.agent), item.inbox_id)
        )
        return UserMessagesSnapshot(
            observed_at=self.clock().astimezone(UTC),
            messages=tuple(messages),
            host_watermarks=dict(sorted(watermarks.items())),
            unavailable_hosts=peer_read.unavailable_hosts,
        )

    async def query_json(self, query: UserMessagesQuery) -> JSONAnswer:
        snapshot = await self.query_cluster(query)
        return 200, snapshot.model_dump_json().encode(), _JSON
