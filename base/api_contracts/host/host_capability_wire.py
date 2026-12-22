# meiva:note
# The Unix-socket wire of the host capabilities an agent's SDK reaches through
# `HostCapabilityService`: schedule writes, schedule-process send, shared-memory search
# and the birth chain. The
# `/mcp` tools of an external agent call the same service; this module is only the socket
# shape of its requests and answers. `host_sdk.py` folds these into the one request and result
# union its client and server speak.
# meiva:link meiva_meta_harness/agent_host/invocation/host_runtime/capabilities/README.md

from __future__ import annotations

from typing import Annotated, ClassVar, Literal

from pydantic import UUID7, AwareDatetime, BaseModel, ConfigDict, Field

from base.api_contracts.host.schedule_capability import (
    Schedule,
    ScheduleId,
    ScheduleOperation,
    ScheduleTriggerKind,
)
from base.api_contracts.memory_search import (
    MEMORY_CONTEXT_MAX_BLOCKS,
    MEMORY_SEARCH_MAX_EXCLUDE,
    MEMORY_SEARCH_MAX_PATH_CHARS,
    MemoryContextBlock,
    MemorySearchPurpose,
)
from base.api_contracts.runtime_event import AgentAlias

# The most hits one memory search answers; `memory_recall_inject_max` is bounded by the same
# number, so a recall request never outgrows it.
MEMORY_SEARCH_MAX_K = 100
# The socket frame limits and default request timeouts shared by the client and server.
MAX_RESTART_LETTER_BYTES = 64 * 1024
# JSON can escape each UTF-8 byte of a letter as six bytes, plus the request fields.
RESTART_REQUEST_LIMIT = 512 * 1024
HOST_SDK_FRAME_LIMIT = RESTART_REQUEST_LIMIT
HOST_SDK_READ_LIMIT = 4 * 1024 * 1024
SDK_DEFAULT_TIMEOUT_SECONDS = 6.0
SDK_SLOW_TIMEOUT_SECONDS = 20.0
# Spawn and self restart check the model against a harness catalogue, possibly on another machine.
SDK_CATALOGUE_TIMEOUT_SECONDS = 45.0


class SdkWire(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    sdk_timeout_seconds: ClassVar[float] = SDK_DEFAULT_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_FRAME_LIMIT

    def sdk_timeout(self) -> float:
        return self.sdk_timeout_seconds

    def sdk_read_limit(self) -> int:
        return self.sdk_read_limit_bytes


class CreateSchedule(SdkWire):
    action: Literal["schedule_create"] = "schedule_create"
    name: Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
    trigger_kind: ScheduleTriggerKind
    message: Annotated[str, Field(min_length=1, pattern=r"\S")]
    target: AgentAlias | None = None
    run_at: AwareDatetime | None = None
    cron_expr: Annotated[str, Field(min_length=1, max_length=256)] | None = None
    interval_seconds: Annotated[int, Field(ge=30)] | None = None
    timezone: Annotated[str, Field(min_length=1, max_length=64)] | None = None
    timeout_seconds: Annotated[int, Field(ge=1, le=86_400)] = 600
    description: Annotated[str, Field(max_length=4096)] | None = None
    enabled: bool = True


class ManageSchedule(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["schedule_manage"] = "schedule_manage"
    schedule_id: ScheduleId
    operation: ScheduleOperation


class SendFromSchedule(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["schedule_send"] = "schedule_send"
    target: AgentAlias
    operation_key: Annotated[str, Field(min_length=1, max_length=256)]
    content: str


class ScheduleWritten(SdkWire):
    result: Literal["schedule_written"] = "schedule_written"
    row: Schedule


type PoolPath = Annotated[str, Field(min_length=1, max_length=MEMORY_SEARCH_MAX_PATH_CHARS)]


class SearchMemory(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["memory_search"] = "memory_search"
    query: Annotated[str, Field(min_length=1, max_length=16_384, pattern=r"\S")]
    k: Annotated[int, Field(ge=1, le=MEMORY_SEARCH_MAX_K)] = 5
    purpose: MemorySearchPurpose
    exclude: tuple[PoolPath, ...] = Field(default=(), max_length=MEMORY_SEARCH_MAX_EXCLUDE)
    context_blocks: tuple[MemoryContextBlock, ...] = Field(
        default=(), max_length=MEMORY_CONTEXT_MAX_BLOCKS
    )
    deadline_seconds: Annotated[float, Field(gt=0, le=15)] | None = None

    def sdk_timeout(self) -> float:
        if self.deadline_seconds is not None:
            # The host stops at the deadline; the margin carries its answer back.
            return self.deadline_seconds + 3
        return self.sdk_timeout_seconds


class MemoryHit(SdkWire):
    path: PoolPath
    description: str
    tags: tuple[str, ...]
    score: float
    chunk: str
    cosine: Annotated[float, Field(allow_inf_nan=False)] | None = None


class MemorySearchRead(SdkWire):
    result: Literal["memory_search"] = "memory_search"
    hits: tuple[MemoryHit, ...]


class ReadBornChain(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["born_chain"] = "born_chain"


class ClaimAlias(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    action: Literal["claim_alias"] = "claim_alias"


class AliasClaimed(SdkWire):
    result: Literal["alias_claimed"] = "alias_claimed"
    alias: AgentAlias


class BornAncestor(SdkWire):
    uuid: UUID7
    alias: AgentAlias | None
    label: str | None
    host: str | None
    depth: Annotated[int, Field(ge=1)]


class BornChainRead(SdkWire):
    result: Literal["born_chain"] = "born_chain"
    ancestors: tuple[BornAncestor, ...]
    # The registered workspace of each ancestor this host runs.
    workspaces: dict[UUID7, str]


type HostCapabilityCall = (
    CreateSchedule | ManageSchedule | SendFromSchedule | SearchMemory | ReadBornChain | ClaimAlias
)
type HostCapabilityResult = ScheduleWritten | MemorySearchRead | BornChainRead | AliasClaimed
