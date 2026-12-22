"""Agent Runtime Protocol (ARP) frame unions and line encoding."""

from typing import Annotated

from pydantic import BaseModel, Field

from base.api_contracts.harness.arp.commands import HarnessInput, SteerCommand
from base.api_contracts.harness.arp.events import ArpEvent, TaggedArpEvent
from base.api_contracts.harness.inputs import (
    CompactFrame,
    InboundPeerFrame,
    InputMember,
    InterruptFrame,
    MeivaPrompt,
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
from base.api_contracts.harness.version import HarnessVersion, HarnessWire

type ArpCommand = Annotated[
    HarnessInput | SteerCommand | InterruptFrame | CompactFrame, Field(discriminator="type")
]


class _CommandLine(HarnessWire):
    version: HarnessVersion
    command: ArpCommand


def parse_command(raw: bytes) -> ArpCommand:
    return _CommandLine.model_validate_json(checked_frame(raw)).command


def dump_command(command: ArpCommand) -> bytes:
    return dump_frame(_CommandLine(version=3, command=command))


class _EventLine(HarnessWire):
    version: HarnessVersion
    event: TaggedArpEvent


def parse_event(raw: bytes) -> ArpEvent:
    return _EventLine.model_validate_json(checked_frame(raw)).event


def dump_event(event: ArpEvent) -> bytes:
    return dump_frame(_EventLine(version=3, event=event))


def dump_frame(frame: BaseModel) -> bytes:
    return frame.model_dump_json().encode("utf-8") + b"\n"


__all__ = [
    "MAX_HARNESS_FRAME_BYTES",
    "RECORD_BATCH_LIMIT",
    "AncestorFrame",
    "ArpCommand",
    "CallUsage",
    "CommittedInput",
    "CommittedTurn",
    "CompactFrame",
    "ContextReading",
    "HostedContextFrame",
    "InboundPeerFrame",
    "InputMember",
    "InterruptFrame",
    "MeivaPrompt",
    "ModelCatalogView",
    "ModelEndpoint",
    "ModelFacts",
    "ModelsRequest",
    "OpeningNote",
    "PromptFacts",
    "PromptRequest",
    "PromptResult",
    "RecallPrompt",
    "RecordBatch",
    "RecordRequest",
    "RenderPrompt",
    "SDKModelRequest",
    "SDKModelResult",
    "TurnRef",
    "UnderstandRequest",
    "UnderstandTarget",
    "WebReadRequest",
    "dump_command",
    "dump_event",
    "dump_frame",
    "input_uuid",
    "parse_command",
    "parse_event",
]


def checked_frame(raw: bytes) -> bytes:
    if len(raw) > MAX_HARNESS_FRAME_BYTES:
        raise ValueError("ARP JSONL frame exceeds its size limit")
    return raw
