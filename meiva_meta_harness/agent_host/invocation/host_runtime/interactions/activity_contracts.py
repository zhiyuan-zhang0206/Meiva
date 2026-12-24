"""Local activity evidence and one bounded cluster activity read."""

import asyncio
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Annotated, Self

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from base.api_contracts.host.status import HostUsageWindow
from meiva_meta_harness.domain.inbox.attention.host_store import FocusSpan, UserSendRow
from meiva_meta_harness.domain.inbox.attention.model import LOOKBACK
from meiva_meta_harness.host.net.read_snapshot import SNAPSHOT_TIMEOUT_S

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


class ActivitySnapshot(_Wire):
    node: Annotated[str, Field(min_length=1)]
    as_of: AwareDatetime
    hours: HostUsageWindow
    recording_since: AwareDatetime
    running: Count
    usage_hourly: tuple[UsageHour, ...]
    turn_activity_hourly: tuple[TurnHour, ...]
    # None for both while this Host cannot read them, which is not the same as "none".
    attention_spans: tuple[FocusSpan, ...] | None
    user_sends: tuple[UserSendRow, ...] | None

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
            for span in self.attention_spans or ()
        ) or any(not start <= send.at < self.as_of for send in self.user_sends or ()):
            raise ValueError("Attention evidence falls outside its snapshot window")


type ReadLocalActivity = Callable[[ActivityRequest], ActivitySnapshot]


async def read_local_activity(
    read: ReadLocalActivity,
    request: ActivityRequest,
) -> ActivitySnapshot:
    async with asyncio.timeout(SNAPSHOT_TIMEOUT_S):
        return await asyncio.to_thread(read, request)
