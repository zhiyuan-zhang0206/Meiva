from __future__ import annotations

import json
import stat
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection, Error
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from zstandard import ZstdError

from base.agents.history.runtime_locators import RecordBodyLocator
from base.agents.history.transcript_timeline.items import ReplyPolicy, format_tool_use
from base.agents.history.transcript_timeline.record.harness import record_file
from base.agents.history.transcript_timeline.record.read import read_sealed_record_bodies
from base.agents.history.transcript_timeline.sent import archived_sent_loader
from base.agents.runtime_events.model import wire_key
from base.agents.runtime_events.provider_binding import (
    RecordBindingPart,
    RecordBindingRange,
    iter_record_binding_batches,
    read_record_binding_range,
)
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript.record_file import (
    MAX_BLOCK_BYTES,
    UnreadRows,
    ZstdRecordFile,
)
from base.paths.private_dir import foreign_owned

from ..config import HexKey

type _PositiveID = Annotated[int, Field(gt=0, le=MAX_SEQ)]
type _PgDigest = Annotated[str, Field(pattern=r"^\\x[0-9a-f]{64}$")]


class _Entry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    publication_id: _PositiveID
    event_seq: _PositiveID
    event_sha256: HexKey
    binding_id: UUID


class ReferenceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    version: Literal[1]
    agent_uuid: UUID
    migration_receipt_sha256: HexKey
    placement_fact_sha256: HexKey
    records: dict[UUID, Path]
    entries: list[_Entry]


class _LegacyPlacement(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    id: _PositiveID
    machine: str
    transfer_revision: Annotated[int, Field(ge=0)]


class _LegacyReply(BaseModel):
    model_config = ConfigDict(strict=True, extra="ignore")

    agent_id: _PositiveID
    seq: _PositiveID
    epoch: Annotated[int, Field(ge=0)]
    kind: Literal["reply"]
    visible: Literal[True]
    provenance: Literal["provider"]
    record_body_unavailable: Literal[False]
    source_key: _PgDigest
    binding_id: UUID
    start_pos: Annotated[int, Field(ge=0)]
    end_pos: _PositiveID
    block_pos: Annotated[int, Field(ge=0)]
    anchor_digest: _PgDigest

    def locator(self, key: bytes) -> RecordBodyLocator:
        return RecordBodyLocator(
            seq=str(self.seq),
            source_key=wire_key(key),
            start=self.start_pos,
            end=self.end_pos,
            block=self.block_pos,
            anchor=self.anchor_digest[2:],
        )


def _fact(conn: Connection, table: str, key: list[int], digest: str) -> str:
    row = object_of(
        conn.execute(
            "SELECT source_sha256, source_json FROM legacy_offline_facts "
            "WHERE source_table=? AND source_key=?",
            (table, json.dumps(key, separators=(",", ":"))),
        ).fetchone
    )
    match row:
        case (str() as stored, str() as source) if stored == digest:
            envelope = b'{"table":"' + table.encode() + b'","row":' + source.encode() + b"}"
            if sha256(envelope).hexdigest() == digest:
                return source
        case _:
            pass
    raise ValueError("frozen reference row differs from the approved evidence")


@dataclass(frozen=True, slots=True)
class _LocatedReply:
    record: Path
    scope: RecordBindingRange
    part: RecordBindingPart
    locator: RecordBodyLocator


def _locate(
    conn: Connection, entry: _Entry, record: Path, placement: _LegacyPlacement, key: bytes
) -> _LocatedReply:
    reply = _LegacyReply.model_validate_json(
        _fact(conn, "agent_runtime_events", [placement.id, entry.event_seq], entry.event_sha256)
    )
    if (reply.agent_id, reply.seq, reply.binding_id, reply.source_key[2:]) != (
        placement.id,
        entry.event_seq,
        entry.binding_id,
        key.hex(),
    ):
        raise ValueError("approved reference does not name this publication")
    scope = read_record_binding_range(conn, reply.binding_id)
    if scope is None or (scope.agent_id, scope.epoch, scope.placement_revision) != (
        placement.id,
        reply.epoch,
        placement.transfer_revision,
    ):
        raise ValueError("reply binding does not match the frozen agent and placement")
    locator = reply.locator(key)
    matches = [
        part
        for part in iter_record_binding_batches(conn, reply.binding_id)
        if locator in part.locators
    ]
    if len(matches) != 1:
        raise ValueError("publication does not have a unique sealed locator")
    return _LocatedReply(record, scope, matches[0], locator)


def _approved_record(location: _LocatedReply, *, euid: int) -> Path:
    path = location.record
    if not path.is_absolute() or path.resolve(strict=True) != path:
        raise ValueError("the approved record must be a canonical local path")
    info = path.lstat()
    if (
        not location.scope.identifies_record_path(path)
        or not stat.S_ISREG(info.st_mode)
        or foreign_owned(info, euid=euid)
        or info.st_mode & 0o022
    ):
        raise ValueError("the approved record does not belong to this protected provider binding")
    return path


@dataclass(slots=True)
class HistoryReferences:
    manifest: ReferenceManifest
    placement: _LegacyPlacement
    euid: int
    entries: dict[int, _Entry]
    remaining: int = MAX_BLOCK_BYTES

    @classmethod
    def open(
        cls, conn: Connection, manifest: ReferenceManifest, *, alias: int, node: str, euid: int
    ) -> HistoryReferences:
        placement = _LegacyPlacement.model_validate_json(
            _fact(conn, "agents_meta", [alias], manifest.placement_fact_sha256)
        )
        entries = {entry.publication_id: entry for entry in manifest.entries}
        if (
            placement.id != alias
            or placement.machine != node
            or len(entries) != len(manifest.entries)
        ):
            raise ValueError("the approved references do not match this agent and owner")
        return cls(manifest, placement, euid, entries)

    def reply(self, conn: Connection, publication_id: int, key: bytes, mode: str) -> str | None:
        entry = self.entries.get(publication_id)
        record = None if entry is None else self.manifest.records.get(entry.binding_id)
        if (
            entry is None
            or record is None
            or mode not in {"naive", "prefix"}
            or self.remaining <= 0
        ):
            return None
        try:
            located = _locate(conn, entry, record, self.placement, key)
            return self._read(conn, located, mode)
        except (OSError, Error, ValueError, RuntimeError, ZstdError):
            return None

    def _read(self, conn: Connection, located: _LocatedReply, mode: str) -> str | None:
        path = _approved_record(located, euid=self.euid)
        part = located.part
        compressed = path.suffix == ".zst"
        budget = part.sealed_end - (0 if compressed else max(0, part.floor - 1))
        if budget > self.remaining:
            return None
        self.remaining -= budget
        source = ZstdRecordFile(path) if compressed else record_file(located.scope.harness, path)
        version = source.watch_signature()
        batch = part.model_copy(update={"locators": (located.locator,)}).body_batch(located.scope)
        replies = read_sealed_record_bodies(
            source,
            batch,
            start_anchor=part.start_anchor,
            policy=ReplyPolicy(explicit_visibility=False, delivery_mode=mode),
            render_tool=format_tool_use,
            load_sent=archived_sent_loader(
                conn,
                agent_id=located.scope.agent_id,
                epoch=located.scope.epoch,
                harness=located.scope.harness,
            ),
            unread=UnreadRows(),
        )
        _ = _approved_record(located, euid=self.euid)
        if version is None or source.watch_signature() != version:
            return None
        item = replies.get(located.locator.seq)
        return (
            item.payload
            if item is not None and item.kind == "agent_chat" and item.user_facing
            else None
        )
