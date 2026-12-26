"""Shared immutable data structures for `UserActivity` roster passes and warm caching."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from uuid import UUID

from base.api_contracts.conversation.live_chat import (
    LiveHostModel,
    LiveOperations,
    LiveUserAgent,
    WorkerObservation,
)
from base.lm.harness import ContextUsage
from base.lm.harness.session import BackgroundItem
from meiva_meta_harness.agent_host.invocation.host_runtime.config import AgentConfig
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.agent_record import (
    AgentRecord,
    ScheduleRuntimeState,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Hosted, Runner

type LiveScheduleWork = Callable[
    [Sequence[UUID]], Awaitable[Mapping[UUID, tuple[BackgroundItem, ...]]]
]
type WorkerKey = tuple[
    AgentRecord, WorkerIdentity, Runner, int | None, int, bool, bool, ScheduleRuntimeState
]
type VisibleDynamicSnapshot = tuple[
    tuple[UUID, ContextUsage | None, LiveHostModel | None, bool | None], ...
]
type WorkerDynamicSnapshot = tuple[tuple[UUID, str | None, bool | None], ...]


@dataclass(frozen=True, slots=True)
class WorkerIdentity:
    """A local Agent below another: born there or nested there by the user. Its alias comes
    from `UserActivity.alias_for`."""

    parent: UUID | None
    """Who created it."""
    label: str | None
    born_displayed: bool
    model: str | None
    nested_under: UUID | None = None
    above: tuple[UUID, ...] = field(init=False, repr=False, compare=False)
    """Every Agent this one is linked under, whether or not the link takes effect."""

    def __post_init__(self) -> None:
        if self.parent is not None and self.nested_under is not None:
            above: tuple[UUID, ...] = (self.parent, self.nested_under)
        elif self.parent is not None:
            above = (self.parent,)
        elif self.nested_under is not None:
            above = (self.nested_under,)
        else:
            above = ()
        object.__setattr__(self, "above", above)


def worker_identity(entry: AgentConfig, model: str | None) -> WorkerIdentity | None:
    if entry.parent is None and entry.nested_under is None:
        return None
    return WorkerIdentity(
        entry.parent, entry.label, entry.display_to_user, model, entry.nested_under
    )


@dataclass(frozen=True, slots=True)
class RosterRead:
    """What one pass reads before it builds rows."""

    hosted: Mapping[UUID, Hosted]
    records: Mapping[UUID, AgentRecord]
    shells: Mapping[UUID, int]
    children: Mapping[UUID, Mapping[UUID, WorkerIdentity]]
    bridge_bindings: Mapping[UUID, bool]


@dataclass(frozen=True, slots=True)
class RosterPassData:
    """What one single-pass roster read returns to `HostLocalAPI.read_roster`."""

    agents: tuple[LiveUserAgent, ...]
    workers: tuple[WorkerObservation, ...]
    birth: dict[UUID, UUID]
    nested: dict[UUID, UUID]
    hosted: Mapping[UUID, Hosted]
    records: Mapping[UUID, AgentRecord]


@dataclass(frozen=True, slots=True)
class PreparedRoster:
    hosted: Mapping[UUID, Hosted]
    birth: dict[UUID, UUID]
    nested: dict[UUID, UUID]
    records: dict[UUID, AgentRecord]
    read: RosterRead
    rows: tuple[LiveUserAgent, ...]
    workers_by_listed: dict[UUID, dict[UUID, WorkerIdentity]]
    remote_identities: dict[UUID, WorkerIdentity]
    missing_external: tuple[UUID, ...] = ()


@dataclass(frozen=True, slots=True)
class WarmRosterPass:
    seq: int
    local_agents: tuple[UUID, ...]
    schedule_agents: tuple[UUID, ...]
    capabilities: LiveOperations
    running: dict[UUID, str]
    shells: dict[UUID, int]
    items: dict[UUID, tuple[BackgroundItem, ...]]
    visible_dynamic: VisibleDynamicSnapshot
    worker_dynamic: WorkerDynamicSnapshot
    result: RosterPassData


def no_workers() -> tuple[
    Mapping[UUID, Mapping[UUID, WorkerIdentity]],
    dict[UUID, dict[UUID, WorkerIdentity]],
    dict[UUID, WorkerIdentity],
]:
    return {}, {}, {}
