"""Local activity evidence and one bounded cluster activity read."""

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from sqlite3 import Error as SQLiteError
from typing import Annotated, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.host.status import HostUsageWindow
from base.db.sqlite.write import WriteConnectionRejectedError
from meiva_meta_harness.agent_host.invocation.agent_message_http import AgentMessagePeerExchange
from meiva_meta_harness.domain.inbox.attention.host_store import FocusSpan, UserSendRow
from meiva_meta_harness.domain.inbox.attention.model import LOOKBACK
from meiva_meta_harness.domain.inbox.host_write import NotCurrentHostError
from meiva_meta_harness.host.net.peer_exchange import PeerErrorReply

from ...peer_pull import PULL_TIMEOUT_S, PeerRead, pull
from ..peer.listener import PeerRoute

ACTIVITY_PEER_PATH = "/host-local/activity-peer"
_REPLY_LIMIT = 8 << 20
_JSON = "application/json"
type Count = Annotated[int, Field(ge=0)]
type Cost = Annotated[float, Field(ge=0, allow_inf_nan=False)]


def activity_duration(hours: HostUsageWindow) -> timedelta:
    return timedelta(minutes=5) if hours == 0 else timedelta(hours=hours)


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class ActivityRequest(_Wire):
    ingress: Annotated[str, Field(min_length=1)]
    as_of: AwareDatetime
    hours: HostUsageWindow

    @model_validator(mode="after")
    def utc_cutoff(self) -> Self:
        if self.as_of.utcoffset() != timedelta(0):
            raise ValueError("Activity cutoff must be UTC")
        return self


class UsageHour(_Wire):
    hour_utc: AwareDatetime
    provider: str
    model: str
    input_tokens: Count
    output_tokens: Count
    cache_read_tokens: Count
    cache_write_tokens: Count
    cache_metered_input_tokens: Count
    cost_usd: Cost
    subscription_cost_usd: Cost
    request_count: Count


class TurnHour(_Wire):
    hour_utc: AwareDatetime
    agents: tuple[UUID7, ...]
    started: Count
    completed: Count
    failed: Count
    reconciliation_required: Count


class ActivitySnapshot(_Wire):
    node: Annotated[str, Field(min_length=1)]
    as_of: AwareDatetime
    hours: HostUsageWindow
    recording_since: AwareDatetime
    running: Count
    usage_hourly: tuple[UsageHour, ...]
    turn_activity_hourly: tuple[TurnHour, ...]
    attention_spans: tuple[FocusSpan, ...]
    user_sends: tuple[UserSendRow, ...]

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        if self.as_of.utcoffset() != timedelta(0) or self.recording_since > self.as_of:
            raise ValueError("Invalid activity timestamps")
        start = self.as_of - activity_duration(self.hours)
        self._validate_buckets(start.replace(minute=0, second=0, microsecond=0))
        self._validate_attention(start - LOOKBACK)
        return self

    def _validate_buckets(self, first_hour: datetime) -> None:
        for row in (*self.usage_hourly, *self.turn_activity_hourly):
            at = row.hour_utc
            if (
                at.utcoffset() != timedelta(0)
                or at.minute
                or at.second
                or at.microsecond
                or not first_hour <= at < self.as_of
            ):
                raise ValueError("Activity hour falls outside its snapshot window")
        if len({(r.hour_utc, r.provider, r.model) for r in self.usage_hourly}) != len(
            self.usage_hourly
        ):
            raise ValueError("Duplicate usage buckets")
        if len({r.hour_utc for r in self.turn_activity_hourly}) != len(self.turn_activity_hourly):
            raise ValueError("Duplicate turn buckets")

    def _validate_attention(self, start: datetime) -> None:
        if any(
            span.ended_at < start
            or span.started_at >= self.as_of
            or span.ended_at < span.started_at
            for span in self.attention_spans
        ) or any(not start <= send.at < self.as_of for send in self.user_sends):
            raise ValueError("Attention evidence falls outside its snapshot window")


type ReadLocalActivity = Callable[[ActivityRequest], ActivitySnapshot]


async def pull_activity(
    exchange: AgentMessagePeerExchange | None,
    nodes: frozenset[str],
    request: ActivityRequest,
) -> PeerRead[ActivitySnapshot]:
    def decode(raw: bytes) -> ActivitySnapshot:
        result = ActivitySnapshot.model_validate_json(raw)
        if (result.as_of, result.hours) != (request.as_of, request.hours):
            raise ValueError("Peer activity reply has a different window")
        return result

    return await pull(
        exchange,
        nodes,
        ACTIVITY_PEER_PATH,
        request.model_dump_json().encode(),
        decode,
        limit=_REPLY_LIMIT,
    )


async def read_local_activity(
    read: ReadLocalActivity,
    request: ActivityRequest,
) -> ActivitySnapshot:
    async with asyncio.timeout(PULL_TIMEOUT_S):
        return await asyncio.to_thread(read, request)


def activity_peer_route(
    node: str,
    known_hosts: frozenset[str],
    read: Callable[[ActivityRequest], Awaitable[ActivitySnapshot]],
) -> PeerRoute:
    def error(status: int, message: str) -> tuple[int, bytes, str]:
        return status, PeerErrorReply(error=message).model_dump_json().encode(), _JSON

    async def receive(raw: bytes) -> tuple[int, bytes, str]:
        try:
            request = ActivityRequest.model_validate_json(raw)
        except ValueError:
            return error(400, "Invalid peer activity request")
        if request.ingress == node or request.ingress not in known_hosts:
            return error(403, "Peer activity sender is not another known Host")
        try:
            reply = (await read(request)).model_dump_json().encode()
        except (
            NotCurrentHostError,
            OSError,
            SQLiteError,
            ValueError,
            WriteConnectionRejectedError,
        ):
            return error(503, "Host activity is unavailable")
        if len(reply) > _REPLY_LIMIT:
            return error(503, "Host activity exceeds the reply limit")
        return 200, reply, _JSON

    return PeerRoute(ACTIVITY_PEER_PATH, receive, 2048)
