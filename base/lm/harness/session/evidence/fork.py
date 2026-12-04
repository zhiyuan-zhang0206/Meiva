# meiva:link base/lm/harness/docs/fork.md

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from base.host.atomic_io import fsync_parent, write_text_atomic
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES


@dataclass(frozen=True)
class PinnedFork:
    operation: UUID
    source_id: int
    locator: str
    source_machine: str


class ContextCut(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_session_id: str
    child_session_id: str
    provider_version: str
    history_digest: str
    inherited_ids: tuple[tuple[str, str], ...]


class EffectFloor(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: str
    end: int = Field(ge=0)
    anchor_digest: str


class CloneEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    context: ContextCut
    effect_floor: EffectFloor


class CloneUnknownError(RuntimeError):
    pass


@dataclass(frozen=True)
class CloneIntent:
    operation: str
    source_session_id: str
    agent_id: int
    cwd: str


@dataclass(frozen=True)
class CloneJournal:
    directory: Path
    intent: CloneIntent
    creation_epoch: int | None = None

    def reserve(self) -> bool:
        self.directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            self.directory.mkdir(mode=0o700)
        except FileExistsError:
            try:
                saved = object_of(json.loads, (self.directory / "intent.json").read_bytes())
            except (OSError, ValueError) as exc:
                raise CloneUnknownError("clone_unknown: incomplete clone intent") from exc
            if saved != asdict(self.intent):
                raise CloneUnknownError("clone_unknown: clone intent identity changed") from None
            return False
        fsync_parent(self.directory)
        write_text_atomic(
            self.directory / "intent.json", json.dumps(asdict(self.intent)), sync_parent=True
        )
        if self.creation_epoch is not None:
            write_text_atomic(
                self.directory / "creation-epoch", str(self.creation_epoch), sync_parent=True
            )
        return True

    def recover(self) -> CloneEvidence | None:
        evidence = read_clone_evidence(self.directory)
        if evidence is None:
            return None
        if evidence.context.source_session_id != self.intent.source_session_id:
            raise CloneUnknownError("clone_unknown: sealed evidence belongs to another source")
        return evidence

    def seal(self, evidence: CloneEvidence) -> None:
        write_text_atomic(
            self.directory / "evidence.json", evidence.model_dump_json(), sync_parent=True
        )


def read_clone_epoch(directory: Path) -> int | None:
    try:
        with (directory / "creation-epoch").open(encoding="utf-8") as stream:
            raw = stream.read(11)
    except FileNotFoundError:
        return None
    if not raw.isascii() or not raw.isdecimal() or len(raw) > 10:
        raise CloneUnknownError("clone_unknown: invalid creation epoch receipt")
    return int(raw)


def read_clone_evidence(directory: Path) -> CloneEvidence | None:
    try:
        raw = (directory / "evidence.json").read_bytes()
    except FileNotFoundError:
        return None
    return CloneEvidence.model_validate_json(raw)


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


# meiva:link base/lm/harness/docs/fork.md
MAX_CLONE_RECORD_BYTES = 256 * 1024 * 1024


def bounded_record(path: Path) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(MAX_CLONE_RECORD_BYTES + 1)
    if len(data) > MAX_CLONE_RECORD_BYTES:
        raise CloneUnknownError("clone_unknown: transcript exceeds the clone evidence budget")
    return data


def source_probe_rows(path: Path) -> Iterator[dict[str, object]]:
    if not path.is_file():
        return
    remaining = MAX_BLOCK_BYTES
    with path.open("rb") as stream:
        while remaining > 0:
            line = stream.readline(remaining)
            if not line.endswith(b"\n"):
                return
            remaining -= len(line)
            yield object_rows(line)[0]


def object_rows(data: bytes) -> list[dict[str, object]]:
    result: list[dict[str, object]] = []
    for line in data.splitlines():
        row = object_of(json.loads, line)
        if not is_object_dict(row):
            raise CloneUnknownError("clone_unknown: invalid provider JSONL row")
        result.append(row)
    return result


def write_effect_floor(path: Path, evidence: CloneEvidence) -> None:
    write_text_atomic(
        path,
        json.dumps(
            {
                "session_id": evidence.context.child_session_id,
                "floor": evidence.effect_floor.end,
            }
        ),
        sync_parent=True,
    )


def verify_effect_floor(floor: EffectFloor) -> None:
    if floor.end == 0:
        return
    with Path(floor.source).open("rb") as stream:
        anchor = stream.read(floor.end)
    if len(anchor) != floor.end or digest(anchor) != floor.anchor_digest:
        raise CloneUnknownError("clone_unknown: sealed rollout prefix changed before binding")
