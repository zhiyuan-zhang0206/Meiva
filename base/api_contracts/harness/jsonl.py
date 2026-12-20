"""Agent Runtime Protocol (ARP) frame unions and line encoding."""

from typing import Annotated

from pydantic import BaseModel, Field, TypeAdapter

from base.api_contracts.harness.frames.drafts import (
    MessageBlockEndedFrame,
    MessageDeltaFrame,
    ToolEndedFrame,
    ToolStartedFrame,
)
from base.api_contracts.harness.frames.session import (
    AcceptedFrame,
    ClaimedFrame,
    ReadyFrame,
    RejectedFrame,
    StartedFrame,
)
from base.api_contracts.harness.frames.terminal import CompactedFrame, ErrorFrame, ResultFrame
from base.api_contracts.harness.inputs import (
    CompactFrame,
    InboundPeerFrame,
    InputFrame,
    InputMember,
    InterruptFrame,
    SteerFrame,
)
from base.api_contracts.harness.model.operations import ModelCatalogView as ModelCatalogView
from base.api_contracts.harness.model.operations import ModelEndpoint as ModelEndpoint
from base.api_contracts.harness.model.operations import ModelFacts as ModelFacts
from base.api_contracts.harness.model.operations import ModelsRequest as ModelsRequest
from base.api_contracts.harness.model.operations import SDKModelRequest as SDKModelRequest
from base.api_contracts.harness.model.operations import SDKModelResult as SDKModelResult
from base.api_contracts.harness.model.operations import UnderstandRequest as UnderstandRequest
from base.api_contracts.harness.model.operations import UnderstandTarget as UnderstandTarget
from base.api_contracts.harness.model.operations import WebReadRequest as WebReadRequest
from base.api_contracts.harness.notes import AncestorFrame, HostedContextFrame, OpeningNote
from base.api_contracts.harness.prompt import PromptFacts as PromptFacts
from base.api_contracts.harness.prompt import PromptRequest as PromptRequest
from base.api_contracts.harness.prompt import PromptResult as PromptResult
from base.api_contracts.harness.prompt import RecallPrompt as RecallPrompt
from base.api_contracts.harness.prompt import RenderPrompt as RenderPrompt
from base.api_contracts.harness.records import RECORD_BATCH_LIMIT as RECORD_BATCH_LIMIT
from base.api_contracts.harness.records import RecordBatch as RecordBatch
from base.api_contracts.harness.records import RecordRequest as RecordRequest
from base.api_contracts.harness.results import CallUsage as CallUsage
from base.api_contracts.harness.results import CommittedInput as CommittedInput
from base.api_contracts.harness.results import CommittedTurn as CommittedTurn
from base.api_contracts.harness.results import ContextReading as ContextReading
from base.api_contracts.harness.results import TurnRef as TurnRef
from base.api_contracts.harness.results import input_uuid
from base.api_contracts.harness.version import MAX_HARNESS_FRAME_BYTES as MAX_HARNESS_FRAME_BYTES

type LaunchableFrame = Annotated[
    InputFrame | SteerFrame | InterruptFrame | CompactFrame, Field(discriminator="type")
]
_LAUNCHABLE: TypeAdapter[LaunchableFrame] = TypeAdapter(LaunchableFrame)


def parse_host_frame(raw: bytes) -> LaunchableFrame:
    return _LAUNCHABLE.validate_json(checked_frame(raw))


type HarnessFrame = Annotated[
    ReadyFrame
    | AcceptedFrame
    | StartedFrame
    | ClaimedFrame
    | RejectedFrame
    | MessageDeltaFrame
    | MessageBlockEndedFrame
    | ToolStartedFrame
    | ToolEndedFrame
    | ResultFrame
    | CompactedFrame
    | ErrorFrame,
    Field(discriminator="type"),
]
_HARNESS: TypeAdapter[HarnessFrame] = TypeAdapter(HarnessFrame)


def parse_harness_frame(raw: bytes) -> HarnessFrame:
    return _HARNESS.validate_json(checked_frame(raw))


def dump_frame(frame: BaseModel) -> bytes:
    return frame.model_dump_json().encode("utf-8") + b"\n"


__all__ = [
    "MAX_HARNESS_FRAME_BYTES",
    "RECORD_BATCH_LIMIT",
    "AcceptedFrame",
    "AncestorFrame",
    "CallUsage",
    "ClaimedFrame",
    "CommittedInput",
    "CommittedTurn",
    "CompactFrame",
    "CompactedFrame",
    "ContextReading",
    "ErrorFrame",
    "HarnessFrame",
    "HostedContextFrame",
    "InboundPeerFrame",
    "InputFrame",
    "InputMember",
    "InterruptFrame",
    "LaunchableFrame",
    "MessageBlockEndedFrame",
    "MessageDeltaFrame",
    "ModelCatalogView",
    "ModelEndpoint",
    "ModelFacts",
    "ModelsRequest",
    "OpeningNote",
    "PromptFacts",
    "PromptRequest",
    "PromptResult",
    "ReadyFrame",
    "RecallPrompt",
    "RecordBatch",
    "RecordRequest",
    "RejectedFrame",
    "RenderPrompt",
    "ResultFrame",
    "SDKModelRequest",
    "SDKModelResult",
    "StartedFrame",
    "SteerFrame",
    "ToolEndedFrame",
    "ToolStartedFrame",
    "TurnRef",
    "UnderstandRequest",
    "UnderstandTarget",
    "WebReadRequest",
    "dump_frame",
    "input_uuid",
    "parse_harness_frame",
    "parse_host_frame",
]


def checked_frame(raw: bytes) -> bytes:
    if len(raw) > MAX_HARNESS_FRAME_BYTES:
        raise ValueError("Meiva Harness JSONL frame exceeds its size limit")
    return raw
