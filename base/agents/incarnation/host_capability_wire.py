# meiva:note
# The Unix-socket wire of the host capabilities an agent's SDK reaches through
# `HostCapabilityService`: schedule writes, shared-memory search and the birth chain. The
# `/mcp` tools of an external agent call the same service; this module is only the socket
# shape of its requests and answers. `host_sdk.py` folds these into the one request and result
# union its client and server speak.
# meiva:link services/agent_runner/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from base.api_contracts.memory_search import (
    MEMORY_SEARCH_MAX_EXCLUDE,
    MEMORY_SEARCH_MAX_PATH_CHARS,
    MemorySearchPurpose,
)
from base.api_contracts.runtime_event import LegacyAgentAlias

# The most hits one memory search answers; `memory_recall_inject_max` is bounded by the same
# number, so a recall request never outgrows it.
MEMORY_SEARCH_MAX_K = 100

type ScheduleReadFields = dict[str, int | str | bool | None]
type ScheduleOperation = Literal["cancel", "enable", "disable", "run_now"]


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


type ScheduleId = Annotated[int, Field(gt=0, le=2**63 - 1)]


class CreateSchedule(_Wire):
    action: Literal["schedule_create"] = "schedule_create"
    name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    trigger_kind: Literal["at", "cron", "every"]
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    target: LegacyAgentAlias | None = None
    run_at: AwareDatetime | None = None
    cron_expr: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    interval_seconds: Annotated[int, Field(ge=30)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=86_400)] = 600
    description: Annotated[str, Field(max_length=4096)] | None = None
    enabled: bool = True
    machine: Annotated[str, Field(min_length=1, max_length=256)] | None = None


class ManageSchedule(_Wire):
    action: Literal["schedule_manage"] = "schedule_manage"
    schedule_id: ScheduleId
    operation: ScheduleOperation


class ScheduleWritten(_Wire):
    result: Literal["schedule_written"] = "schedule_written"
    row: ScheduleReadFields


type PoolPath = Annotated[str, Field(min_length=1, max_length=MEMORY_SEARCH_MAX_PATH_CHARS)]


class SearchMemory(_Wire):
    action: Literal["memory_search"] = "memory_search"
    query: Annotated[str, Field(min_length=1, max_length=16_384, pattern=r"\S")]
    k: Annotated[int, Field(ge=1, le=MEMORY_SEARCH_MAX_K)] = 5
    purpose: MemorySearchPurpose
    exclude: tuple[PoolPath, ...] = Field(default=(), max_length=MEMORY_SEARCH_MAX_EXCLUDE)
    deadline_seconds: Annotated[float, Field(gt=0, le=15)] | None = None


class MemoryHit(_Wire):
    path: PoolPath
    description: str
    tags: tuple[str, ...]
    score: float
    chunk: str


class MemorySearchRead(_Wire):
    result: Literal["memory_search"] = "memory_search"
    hits: tuple[MemoryHit, ...]


class ReadBornChain(_Wire):
    action: Literal["born_chain"] = "born_chain"


class BornAncestor(_Wire):
    agent_id: LegacyAgentAlias
    label: str | None
    machine: str | None
    depth: Annotated[int, Field(ge=1)]


class BornChainRead(_Wire):
    result: Literal["born_chain"] = "born_chain"
    ancestors: tuple[BornAncestor, ...]


type HostCapabilityCall = CreateSchedule | ManageSchedule | SearchMemory | ReadBornChain
type HostCapabilityResult = ScheduleWritten | MemorySearchRead | BornChainRead
