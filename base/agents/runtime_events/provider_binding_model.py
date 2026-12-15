from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.runtime_locators import (
    MAX_BODY_BATCH,
    Digest,
    Position,
    RecordBodyBatch,
    RecordBodyLocator,
    RecordBodyRange,
    validate_record_locators,
)


class RecordBindingRange(RecordBodyRange):
    start_anchor: Digest

    @model_validator(mode="after")
    def check_empty_seal(self) -> Self:
        if self.floor == self.sealed_end and self.start_anchor != self.seal_anchor:
            raise ValueError("An empty provider range must preserve its start anchor")
        return self

    def identifies_record_path(self, path: Path) -> bool:
        match self.harness:
            case "claude_code":
                return path.name == f"{self.session_id}.jsonl"
            case "codex":
                return path.name.startswith("rollout-") and path.name.endswith(
                    (f"-{self.session_id}.jsonl", f"-{self.session_id}.jsonl.zst")
                )
            case "antigravity":
                return (
                    path.name in {"transcript_full.jsonl", "transcript.jsonl"}
                    and path.parent.name == "logs"
                    and path.parent.parent.name == ".system_generated"
                    and path.parent.parent.parent.name == self.session_id
                ) or (
                    path.name == "record.jsonl" and path.parent.parent.name == self.binding_id.hex
                )


class RecordBindingPart(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    floor: Position
    sealed_end: Position
    start_anchor: Digest
    seal_anchor: Digest
    locators: tuple[RecordBodyLocator, ...] = Field(max_length=MAX_BODY_BATCH)

    @model_validator(mode="after")
    def check_part(self) -> Self:
        if self.floor >= self.sealed_end:
            raise ValueError("A provider binding part must have a positive extent")
        validate_record_locators(self.locators, floor=self.floor, sealed_end=self.sealed_end)
        return self

    def body_batch(self, scope: RecordBindingRange) -> RecordBodyBatch:
        return RecordBodyBatch.model_validate(
            scope.model_dump(exclude={"start_anchor"}) | self.model_dump(exclude={"start_anchor"})
        )


class UnsupportedHarnessError(ValueError): ...


class BindingConflictError(ValueError): ...


@dataclass(frozen=True, slots=True)
class StoredBinding:
    batch: RecordBodyBatch
    start_anchor: str


@dataclass(frozen=True, slots=True)
class BindingFailure:
    reason: Literal[
        "unreadable",
        "over_budget",
        "truncated",
        "unsealed_tail",
        "source_changed",
        "replaced",
        "wrong_record",
        "seal_anchor",
        "boundary",
        "anchor",
        "body",
    ]
    seq: str | None = None


@dataclass(frozen=True, slots=True)
class BindingCheck:
    failures: tuple[BindingFailure, ...]

    @property
    def ok(self) -> bool:
        return not self.failures


class StagedRecordBindingError(ValueError):
    def __init__(self, scope: RecordBindingRange, failure: BindingFailure) -> None:
        self.failure = failure
        suffix = "" if failure.seq is None else f" (seq {failure.seq})"
        super().__init__(f"Provider binding {scope.binding_id}: {failure.reason}{suffix}")
