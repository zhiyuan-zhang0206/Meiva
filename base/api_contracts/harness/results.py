"""Committed Meiva Harness evidence carried by ARP and the record command."""

from typing import Annotated, Literal, Self
from uuid import UUID, uuid5

from pydantic import AwareDatetime, Field, model_validator

from base.api_contracts.harness.timeline_item import TimelineItem
from base.api_contracts.harness.version import HarnessWire
from base.api_contracts.runtime_event import MAX_SEQ

_INPUT_UUID_NAMESPACE = UUID("0f4e8e2c-6a3b-4c8d-9a56-2f9c1b7d4e31")

type OpaqueId = Annotated[str, Field(min_length=1, max_length=256, pattern=r"\S")]
type InputKey = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"\S")]
type Count = Annotated[int, Field(ge=0)]
type InboxId = Annotated[int, Field(gt=0, le=MAX_SEQ)]


def input_uuid(input_key: str) -> str:
    """The deterministic uuid an input is delivered under in ``consumed_inputs``."""
    if not input_key.strip():
        raise ValueError("an input key needs a value")
    return str(uuid5(_INPUT_UUID_NAMESPACE, input_key))


class TurnRef(HarnessWire):
    session_id: OpaqueId
    turn_id: OpaqueId
    checkpoint_id: OpaqueId

    def __hash__(self) -> int:
        return hash((self.session_id, self.turn_id, self.checkpoint_id))


class CommittedInput(HarnessWire):
    input_key: InputKey
    input_uuid: UUID
    inbox_id: InboxId | None

    @model_validator(mode="after")
    def validate_input_identity(self) -> Self:
        if str(self.input_uuid) != input_uuid(self.input_key):
            raise ValueError("Committed input UUID differs from its input key")
        return self


class CallUsage(HarnessWire):
    call_id: OpaqueId
    inbox_id: InboxId | None
    occurred_at: AwareDatetime
    model: str | None
    tokens_in: Count
    tokens_out: Count
    tokens_reasoning: Count
    cache_read: Count | None
    cache_write_5m: Count
    cache_write_1h: Count
    cache_write_30m: Count
    cost_usd: float | None = Field(ge=0, allow_inf_nan=False)


class ContextReading(HarnessWire):
    used_tokens: Count
    window_tokens: Annotated[int, Field(gt=0)] | None


class CommittedTurn(HarnessWire):
    ref: TurnRef
    status: Literal["completed", "interrupted", "failed"]
    started_at: AwareDatetime | None
    ended_at: AwareDatetime
    inputs: tuple[CommittedInput, ...]
    reply: str | None
    items: tuple[TimelineItem, ...]
    usage: tuple[CallUsage, ...]
    context: ContextReading | None

    @property
    def input_keys(self) -> tuple[str, ...]:
        return tuple(item.input_key for item in self.inputs)

    @model_validator(mode="after")
    def validate_membership(self) -> Self:
        if len(set(self.input_keys)) != len(self.inputs):
            raise ValueError("Committed turn repeats an input key")
        inbox_ids = {item.inbox_id for item in self.inputs}
        if len({call.call_id for call in self.usage}) != len(self.usage):
            raise ValueError("Committed turn repeats a usage call")
        if any(call.inbox_id is not None and call.inbox_id not in inbox_ids for call in self.usage):
            raise ValueError("Committed call attributes usage to a different turn")
        return self
