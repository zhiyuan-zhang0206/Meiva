"""Strict Meiva Harness record requests and their complete responses."""

from collections import Counter
from pathlib import Path
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import Field, model_validator

from base.api_contracts.harness.results import CallUsage, CommittedTurn, InputKey, TurnRef
from base.api_contracts.harness.version import HarnessVersion, HarnessWire, Nonempty

RECORD_BATCH_LIMIT = 64


class RecordRequest(HarnessWire):
    version: HarnessVersion
    type: Literal["read_records"]
    agent: UUID
    thread_id: Nonempty
    meiva_home: Path
    input_keys: tuple[InputKey, ...]
    turn_refs: tuple[TurnRef, ...]

    @model_validator(mode="after")
    def validate_query(self) -> Self:
        if not self.meiva_home.is_absolute():
            raise ValueError("Record request meiva_home must be absolute")
        if not 0 < len(self.input_keys) + len(self.turn_refs) <= RECORD_BATCH_LIMIT:
            raise ValueError("Record request must query a bounded nonempty batch")
        if len(set(self.input_keys)) != len(self.input_keys) or len(set(self.turn_refs)) != len(
            self.turn_refs
        ):
            raise ValueError("Record request repeats a query item")
        if any(ref.session_id != str(self.thread_id) for ref in self.turn_refs):
            raise ValueError("Record reference belongs to a different thread")
        return self


class UnreadableTurn(HarnessWire):
    """A checkpoint that cannot be decoded, and the requested inputs it took. It has no id when
    what is damaged is the row that says which checkpoint took the input."""

    checkpoint_id: Nonempty | None
    input_keys: Annotated[tuple[InputKey, ...], Field(min_length=1)]
    detail: str


class RecordBatch(HarnessWire):
    """The committed turns behind the requested items, those that cannot be read, and every model
    call made while the requested inputs were worked on, whether or not their turn was committed.

    `unreadable_calls` says why some of those calls are missing. It tells nothing of the turns."""

    version: HarnessVersion
    type: Literal["record_batch"]
    agent: UUID
    thread_id: Nonempty
    turns: tuple[CommittedTurn, ...]
    calls: tuple[CallUsage, ...]
    unreadable_calls: str | None
    consumed_without_final: tuple[InputKey, ...]
    unreadable: tuple[UnreadableTurn, ...]
    missing_input_keys: tuple[InputKey, ...]
    missing_turn_refs: tuple[TurnRef, ...]

    def check_request(self, request: RecordRequest) -> None:
        if (self.agent, self.thread_id) != (request.agent, request.thread_id):
            raise ValueError("Record response belongs to a different agent thread")
        refs = {turn.ref for turn in self.turns}
        keys = set(request.input_keys)
        refs_requested = set(request.turn_refs)
        if len(refs) != len(self.turns) or any(
            turn.ref.session_id != str(self.thread_id)
            or (turn.ref not in refs_requested and not keys.intersection(turn.input_keys))
            for turn in self.turns
        ):
            raise ValueError("Record response contains an unexpected committed turn")
        accounted_refs = [*(refs & refs_requested), *self.missing_turn_refs]
        if self._accounted_keys(keys) != Counter(request.input_keys):
            raise ValueError("Record response does not partition the requested input keys")
        if Counter(accounted_refs) != Counter(request.turn_refs):
            raise ValueError("Record response does not partition the requested turn references")

    def _accounted_keys(self, requested: set[str]) -> Counter[str]:
        committed = (key for turn in self.turns for key in turn.input_keys if key in requested)
        unreadable = (key for turn in self.unreadable for key in turn.input_keys)
        return Counter(
            (*committed, *unreadable, *self.consumed_without_final, *self.missing_input_keys)
        )


class ForkThreadRequest(HarnessWire):
    version: HarnessVersion
    type: Literal["fork_thread"]
    source_agent: UUID
    source_thread_id: Nonempty
    target_agent: UUID
    target_thread_id: Nonempty
    meiva_home: Path
    darwin: bool

    @model_validator(mode="after")
    def validate_fork(self) -> Self:
        if not self.meiva_home.is_absolute():
            raise ValueError("Fork request meiva_home must be absolute")
        if self.source_agent == self.target_agent:
            raise ValueError("Fork target agent must differ from source agent")
        return self


class ForkThreadResult(HarnessWire):
    version: HarnessVersion
    type: Literal["thread_forked"]
    source_agent: UUID
    target_agent: UUID
    target_thread_id: Nonempty
    checkpoints: Annotated[int, Field(ge=1)]

    def check_request(self, request: ForkThreadRequest) -> None:
        if (
            self.source_agent,
            self.target_agent,
            self.target_thread_id,
        ) != (request.source_agent, request.target_agent, request.target_thread_id):
            raise ValueError("Fork response belongs to a different agent thread")
