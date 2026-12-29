"""Requests and replies on the Host capability socket."""

from typing import ClassVar, Literal

from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_READ_LIMIT,
    SDK_SLOW_TIMEOUT_SECONDS,
    ScheduleId,
    SdkWire,
)
from base.api_contracts.host.capabilities.schedule_capability import Schedule


class ReadScheduleDirectory(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_schedules"] = "read_schedules"


class ReadScheduleDetails(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["read_schedule"] = "read_schedule"
    schedule_id: ScheduleId


class ScheduleDirectoryRead(SdkWire):
    result: Literal["schedule_directory"] = "schedule_directory"
    rows: tuple[Schedule, ...]
