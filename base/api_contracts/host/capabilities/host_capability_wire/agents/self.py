"""Requests and replies on the Host capability socket."""

from typing import Annotated, ClassVar, Literal

from pydantic import (
    AfterValidator,
    Field,
)

from base.api_contracts.conversation.timeline.timeline_v4 import (
    DEFAULT_TIMELINE_PAGE_LIMIT,
    MAX_TIMELINE_PAGE_LIMIT,
    TimelinePageV4,
)
from base.api_contracts.host.capabilities.host_capability_wire import (
    HOST_SDK_READ_LIMIT,
    MAX_RESTART_LETTER_BYTES,
    SDK_CATALOGUE_TIMEOUT_SECONDS,
    SDK_SLOW_TIMEOUT_SECONDS,
    SdkWire,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.api_contracts.runtime.events import ConfirmedSeq, Seq


class SelfRestartOverlay(SdkWire):
    harness: Harness
    llm_model: Annotated[str, Field(pattern=r"\S", max_length=256)]
    reasoning_effort: str | None = None


def _restart_letter(value: str) -> str:
    if len(value.encode("utf-8")) > MAX_RESTART_LETTER_BYTES:
        raise ValueError("A restart letter is at most 64 KiB of UTF-8")
    return value


type RestartLetter = Annotated[str, AfterValidator(_restart_letter)]


class RestartSelf(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_CATALOGUE_TIMEOUT_SECONDS
    action: Literal["self_restart"] = "self_restart"
    message: RestartLetter
    config_overlay: SelfRestartOverlay


class RestartQueued(SdkWire):
    result: Literal["restart_queued"] = "restart_queued"


class ReadSelfTimeline(SdkWire):
    sdk_timeout_seconds: ClassVar[float] = SDK_SLOW_TIMEOUT_SECONDS
    sdk_read_limit_bytes: ClassVar[int] = HOST_SDK_READ_LIMIT
    action: Literal["self_timeline"] = "self_timeline"
    before_seq: ConfirmedSeq | None = None
    after_seq: Seq | None = None
    limit: Annotated[int, Field(ge=1, le=MAX_TIMELINE_PAGE_LIMIT)] = DEFAULT_TIMELINE_PAGE_LIMIT


class SelfTimelineRead(SdkWire):
    result: Literal["self_timeline_read"] = "self_timeline_read"
    page: TimelinePageV4
