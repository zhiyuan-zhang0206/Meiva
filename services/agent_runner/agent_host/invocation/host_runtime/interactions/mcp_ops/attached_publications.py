"""Ordinary publications owned by the home of a paired Antigravity session."""

import json
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from os import fstat
from sqlite3 import Connection

from base.agents.messages.reply_intent import parse_reply_visibility
from base.agents.to_user.delivery.inline import visible_inline_content
from base.agents.to_user.delivery.sqlite_store import (
    StoredPublication,
    append_inline_publication,
    publication_by_key,
)
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.antigravity.transcript.window import desktop_final, desktop_input_id
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, FileRow, RecordFile
from services.agent_runner.agent_host.invocation.host_local import ClientBinding


@dataclass(frozen=True, slots=True)
class AnchoredReply:
    key: str
    inbox_id: int
    content: str | None
    native_key: str


def _scan_suffix(
    conn: Connection, binding: ClientBinding, admissions: Mapping[str, int]
) -> tuple[AnchoredReply, ...]:
    prefix = object_of(
        conn.execute(
            "SELECT device,inode,end_offset,sha256 FROM host_client_record_prefix WHERE binding_id=?",
            (binding.binding_id,),
        ).fetchone
    )
    match prefix:
        case (int() as dev, int() as inode, int() as end, bytes() as digest):
            pass
        case _:
            return ()
    with binding.record_path.open("rb") as stream:
        before = fstat(stream.fileno())
        if (before.st_dev, before.st_ino) != (dev, inode) or before.st_size < end:
            return ()
        hasher = sha256()
        remaining = end
        last = b"\n"
        while remaining:
            chunk = stream.read(min(remaining, 1024 * 1024))
            if not chunk:
                return ()
            remaining -= len(chunk)
            hasher.update(chunk)
            last = chunk[-1:]
        if hasher.digest() != digest or last != b"\n":
            return ()
    file = RecordFile(binding.record_path)
    upper = file.complete_end()
    if upper < end or upper > before.st_size:
        return ()
    anchors = _anchors(_blocks(file, end, upper), admissions, binding)
    after = binding.record_path.stat()
    if (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns) != (
        dev,
        inode,
        before.st_size,
        before.st_mtime_ns,
    ):
        return ()
    return anchors


def _blocks(file: RecordFile, start: int, end: int) -> Iterator[FileRow]:
    while start < end:
        block = file.rows_forward(start, min(1024 * 1024, end - start))
        if block.end == start:
            block = file.rows_forward(start, min(MAX_BLOCK_BYTES, end - start))
        if block.end == start:
            raise ValueError("Native row exceeds the record scan budget")
        yield from block.rows
        start = block.end


def _anchors(
    rows: Iterable[FileRow], admissions: Mapping[str, int], binding: ClientBinding
) -> tuple[AnchoredReply, ...]:
    result: dict[str, AnchoredReply | None] = {}
    current: str | None = None
    for row in rows:
        kind = row.row.get("type")
        if kind == "USER_INPUT":
            current = None
            native = desktop_input_id(row)
            if native is None or native not in admissions:
                continue
            if native in result:
                result[native] = None
                continue
            key = sha256(
                f"{binding.binding_id}:{row.offset}:{row.end}:{native}".encode()
            ).hexdigest()
            result[native] = AnchoredReply(key, admissions[native], None, native)
            current = native
        elif current is not None and (anchor := result[current]) is not None:
            if kind in ("PLANNER_RESPONSE", "ERROR_MESSAGE"):
                result[current] = replace(anchor, content=_visible_final(row))
    return tuple(anchor for anchor in result.values() if anchor is not None)


def _visible_final(row: FileRow) -> str | None:
    content = desktop_final(row)
    visible = None if content is None else parse_reply_visibility(content)
    return visible[0] if visible is not None and visible[1] and visible[0].strip() else None


def anchored_replies(conn: Connection, binding: ClientBinding) -> tuple[AnchoredReply, ...]:
    admissions: dict[str, int] = {}
    rows = conn.execute(
        "SELECT a.native_key,a.inbox_id FROM host_client_admission a "
        "JOIN host_client_inbox_ack k USING(inbox_id) WHERE k.binding_id=?",
        (binding.binding_id,),
    )
    for row in object_sequence(rows.fetchall()):
        match row:
            case (str() as native, int() as inbox_id):
                admissions[native] = inbox_id
            case _:
                raise ValueError("Malformed native admission")
    if not admissions:
        return ()
    return _scan_suffix(conn, binding, admissions)


def _winner(conn: Connection, reply_key: str) -> StoredPublication | None:
    row = object_of(
        conn.execute(
            "SELECT p.source_key FROM host_client_reply r JOIN agent_publications p "
            "ON p.id=r.publication_id WHERE r.reply_key=?",
            (reply_key,),
        ).fetchone
    )
    match row:
        case (str() as source,):
            return publication_by_key(conn, source)
        case _:
            return None


def finalize(
    conn: Connection,
    anchor: AnchoredReply,
    at: datetime,
    *,
    key: str,
    content: str,
    suggestions: tuple[str, ...] = (),
) -> StoredPublication:
    existing = _winner(conn, anchor.key)
    if existing is not None:
        return existing
    item = append_inline_publication(conn, key, content, created_at=at, suggestions=suggestions)
    _ = conn.execute("INSERT INTO host_client_reply VALUES (?,?)", (anchor.key, item.id))
    _ = conn.execute(
        "INSERT INTO host_client_publication_link VALUES (?,?)", (item.id, anchor.inbox_id)
    )
    return item


def publish_explicit(
    conn: Connection,
    binding: ClientBinding,
    *,
    operation: str,
    content: str,
    suggestions: tuple[str, ...],
    inbox_id: int | None,
    now: datetime,
    native_key: str | None = None,
) -> StoredPublication:
    visible = visible_inline_content(content)
    if visible is None:
        raise ValueError("The publication requires visible content")
    digest = sha256(json.dumps([content, suggestions, inbox_id, native_key]).encode()).hexdigest()
    key = f"client-explicit:{binding.binding_id}:{operation}"
    previous = object_of(
        conn.execute(
            "SELECT r.digest,p.source_key FROM host_client_display_receipt r JOIN agent_publications p "
            "ON p.id=r.publication_id WHERE r.operation_key=?",
            (key,),
        ).fetchone
    )
    match previous:
        case (str() as stored, str() as source):
            if stored != digest:
                raise ValueError("Operation key identifies a different publication")
            publication = publication_by_key(conn, source)
            if publication is None:
                raise ValueError("Publication receipt has no body")
            return publication
        case None:
            pass
        case _:
            raise ValueError("Malformed explicit publication receipt")
    # The caller supplies the proved native input key to claim this turn.
    anchor = (
        next(
            (
                a
                for a in anchored_replies(conn, binding)
                if a.inbox_id == inbox_id and a.native_key == native_key
            ),
            None,
        )
        if inbox_id is not None and native_key is not None
        else None
    )
    if native_key is not None and anchor is None:
        raise ValueError("Native opening has not been proved for this inbox item")
    publication = (
        append_inline_publication(conn, key, visible, created_at=now, suggestions=suggestions)
        if anchor is None
        else finalize(conn, anchor, now, key=key, content=visible, suggestions=suggestions)
    )
    _ = conn.execute(
        "INSERT INTO host_client_display_receipt VALUES (?,?,?)", (key, digest, publication.id)
    )
    return publication
