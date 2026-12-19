# meiva:note
# The SDK registration of one schedule script run: the process the engine started and the state
# of the call ordinals it reserved. The process is a caller only while the engine still lists
# the run as its running slot; `HostSDKServer` authenticates it and checks that slot, and
# `HostCapabilityService` reserves and sends through this record.

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from itertools import count
from threading import Lock
from uuid import UUID

from base.native_process.ownership import OwnedProcess

type ScheduleCallKey = tuple[int, str, int | float, int]


@dataclass(slots=True)
class ScheduleProcess:
    process: OwnedProcess
    schedule_id: int
    nominal: datetime
    ordinals: Iterator[int] = field(default_factory=lambda: count(1))
    calls: dict[ScheduleCallKey, tuple[UUID, str | None]] = field(default_factory=dict)
    lock: Lock = field(default_factory=Lock)
