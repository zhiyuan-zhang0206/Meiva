"""Read Codex thread inheritance and independently anchor the child's rollout."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Iterator, Mapping
from io import BytesIO
from itertools import chain
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict
from zstandard import ZstdError

from base.host.atomic_io import write_text_atomic
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.codex.frames import JsonObject
from base.lm.harness.codex.reconciliation.rollout import codex_home
from base.lm.harness.registry import SessionRecord
from base.lm.harness.session.evidence.fork import (
    MAX_CLONE_RECORD_BYTES,
    CloneEvidence,
    CloneJournal,
    CloneUnknownError,
    ContextCut,
    EffectFloor,
    bounded_record,
    digest,
    object_rows,
)
from base.lm.harness.session.transcript.record_file import MAX_BLOCK_BYTES, decode_zstd_record

Call = Callable[[str, JsonObject], Awaitable[JsonObject]]
_PAGE_SIZE = 32
_MAX_PAGES = 512
_MAX_SOURCE_ROLLOUTS = 32


def fork_thread_request(source_thread_id: str, *, cwd: str) -> tuple[str, JsonObject]:
    return (
        "thread/fork",
        {
            "threadId": source_thread_id,
            "cwd": cwd,
            "excludeTurns": True,
            "deferGoalContinuation": True,
        },
    )


class _ForkReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    child: str
    mode: Literal["paginated", "legacy"]
    rollout: str | None


def _fork_child(result: JsonObject, source: str) -> _ForkReceipt:
    thread = result.get("thread")
    if not is_object_dict(thread) or thread.get("forkedFromId") != source:
        raise CloneUnknownError("clone_unknown: Codex reply does not identify the fork source")
    child, mode = thread.get("id"), thread.get("historyMode")
    if (
        not isinstance(child, str)
        or child == source
        or (not isinstance(mode, str) or mode not in {"legacy", "paginated"})
    ):
        raise CloneUnknownError("clone_unknown: Codex reply has an unrecognized child identity")
    if str(UUID(child)) != child:
        raise CloneUnknownError("clone_unknown: Codex reply has an invalid child thread ID")
    path = thread.get("path")
    if path is not None and (not isinstance(path, str) or not path):
        raise CloneUnknownError("clone_unknown: Codex reply has an invalid rollout location")
    return _ForkReceipt(
        child=child,
        mode="legacy" if mode == "legacy" else "paginated",
        rollout=path,
    )


async def _history(call: Call, thread: str) -> list[dict[str, object]]:
    params: JsonObject = {
        "threadId": thread,
        "limit": _PAGE_SIZE,
        "itemsView": "full",
        "sortDirection": "asc",
    }
    seen: set[str] = set()
    turns: list[dict[str, object]] = []
    bytes_read = 0
    for _ in range(_MAX_PAGES):
        page = await call("thread/turns/list", params)
        data = page.get("data")
        if not is_object_list(data):
            raise CloneUnknownError("clone_unknown: Codex thread history is missing")
        for row in data:
            if not is_object_dict(row) or row.get("itemsView") != "full":
                raise CloneUnknownError(
                    "clone_unknown: a Codex history page did not include full turns"
                )
            bytes_read += len(json.dumps(row).encode())
            if bytes_read > MAX_CLONE_RECORD_BYTES:
                raise CloneUnknownError(
                    "clone_unknown: Codex history exceeds the clone evidence budget"
                )
            turns.append(row)
        cursor = page.get("nextCursor")
        if cursor is None:
            return turns
        if not isinstance(cursor, str) or not cursor or cursor in seen:
            raise CloneUnknownError("clone_unknown: invalid Codex history cursor")
        seen.add(cursor)
        params["cursor"] = cursor
    raise CloneUnknownError("clone_unknown: Codex history exceeds the clone evidence budget")


def _members(turn: dict[str, object]) -> tuple[str, list[str]]:
    turn_id, items = turn.get("id"), turn.get("items")
    if not isinstance(turn_id, str) or not turn_id or not is_object_list(items):
        raise CloneUnknownError("clone_unknown: a Codex turn has no identity or item list")
    item_ids: list[str] = []
    for item in items:
        item_id = item.get("id") if is_object_dict(item) else None
        if not isinstance(item_id, str) or not item_id:
            raise CloneUnknownError("clone_unknown: a Codex turn contains an unidentified item")
        item_ids.append(item_id)
    return turn_id, item_ids


def _context(
    parent: list[dict[str, object]],
    child: list[dict[str, object]],
    *,
    source_id: str,
    child_id: str,
    version: str,
) -> ContextCut:
    inherited = [_members(turn) for turn in child]
    source = [_members(turn) for turn in parent]
    # meiva:link base/lm/harness/docs/fork.md
    if len(inherited) > len(source):
        raise CloneUnknownError("clone_unknown: Codex child history exceeds its source")
    identities: list[tuple[str, str]] = []
    for (turn, items), (parent_turn, parent_items) in zip(inherited, source, strict=False):
        if turn != parent_turn or items != parent_items[: len(items)]:
            raise CloneUnknownError("clone_unknown: Codex child history diverges from its source")
        identities.extend([(turn, ""), *((turn, item) for item in items)])
    return ContextCut(
        source_session_id=source_id,
        child_session_id=child_id,
        provider_version=version,
        history_digest=digest(json.dumps(child, sort_keys=True).encode()),
        inherited_ids=tuple(identities),
    )


def _settings(row: dict[str, object], payload: dict[str, object], thread: str) -> bool:
    return (
        row.get("type") == "event_msg"
        and payload.get("type") == "thread_settings_applied"
        and payload.get("thread_id") == thread
        and payload.get("session_id") in (None, thread)
        and payload.get("turn_id") is None
    )


def _legacy_source_rows(path: Path) -> Iterator[dict[str, object]]:
    for line in BytesIO(bounded_record(path)):
        if not line.endswith(b"\n"):
            return
        row = object_rows(line)[0]
        payload = row.get("payload")
        if not is_object_dict(payload):
            raise CloneUnknownError("clone_unknown: invalid Codex source rollout row")
        # meiva:link base/lm/harness/docs/fork.md
        kind = row.get("type"), payload.get("type")
        if row.get("type") == "turn_context" or kind in (
            ("event_msg", "item_completed"),
            ("response_item", "additional_tools"),
        ):
            continue
        yield _legacy_copy_row(row, payload)


def _legacy_copy_row(row: dict[str, object], payload: dict[str, object]) -> dict[str, object]:
    normalized = dict(payload)
    if row.get("type") == "session_meta":
        normalized.setdefault("session_id", normalized.get("id"))
        normalized.setdefault("history_mode", "legacy")
        normalized.setdefault("base_instructions", None)
    if row.get("type") == "response_item" and normalized.get("type") == "reasoning":
        normalized.setdefault("content", None)
    if row.get("type") == "compacted":
        normalized.setdefault("compaction_response_id", None)
        normalized.setdefault("latest_token_usage_record", None)
    return {
        **{key: value for key, value in row.items() if key not in ("timestamp", "ordinal")},
        "payload": normalized,
    }


def _turn_start(row: dict[str, object], payload: dict[str, object]) -> str | None:
    turn = payload.get("turn_id")
    if (
        isinstance(turn, str)
        and row.get("type") == "event_msg"
        and payload.get("type") in ("task_started", "turn_started")
    ):
        return turn
    return None


def _legacy_extent(
    lines: list[bytes],
    parent: Iterator[dict[str, object]],
    inherited: tuple[str, ...],
    *,
    source: str,
    child: str,
) -> int:
    extent = 0
    lineage: set[str] = set()
    next_source: object = source
    inherited_set = frozenset(inherited)
    turns: list[str] = []
    for line in lines:
        row = object_rows(line)[0]
        payload = row.get("payload")
        if not is_object_dict(payload):
            break
        if _settings(row, payload, child) and lineage and tuple(turns) == inherited:
            return extent + len(line)
        if _legacy_copy_row(row, payload) != next(parent, None):
            break
        if row.get("type") == "session_meta":
            if (
                not isinstance(next_source, str)
                or payload.get("id") != next_source
                or next_source in lineage
            ):
                break
            lineage.add(next_source)
            next_source = payload.get("forked_from_id")
        elif not lineage or not _inherited_row(row, payload, lineage, inherited_set):
            break
        turn = _turn_start(row, payload)
        if turn is not None:
            turns.append(turn)
        extent += len(line)
    raise CloneUnknownError("clone_unknown: no exact Codex legacy rollout boundary")


def _inherited_row(
    row: dict[str, object],
    payload: dict[str, object],
    lineage: set[str],
    inherited: frozenset[str],
) -> bool:
    threads = (payload.get("thread_id"), payload.get("session_id"))
    if any(
        value is not None and (not isinstance(value, str) or value not in lineage)
        for value in threads
    ):
        return False
    turn = payload.get("turn_id")
    if row.get("type") == "token_usage_record" and (threads[0] is None or turn is None):
        return False
    return turn is None or (isinstance(turn, str) and turn in inherited)


def _verify_child_rows(lines: list[bytes], inherited: frozenset[str], *, child: str) -> None:
    for line in lines:
        row = object_rows(line)[0]
        payload = row.get("payload")
        if not is_object_dict(payload) or row.get("type") == "session_meta":
            raise CloneUnknownError("clone_unknown: unexpected row after Codex fork header")
        threads = (payload.get("thread_id"), payload.get("session_id"))
        turn = payload.get("turn_id")
        if (
            child not in threads
            or any(identity not in (None, child) for identity in threads)
            or any(
                value is not None and (not isinstance(value, str) or value in inherited)
                for value in (turn, payload.get("root_turn_id"))
            )
            or (row.get("type") == "token_usage_record" and not turn)
        ):
            raise CloneUnknownError("clone_unknown: unproven child row after Codex fork header")


def _unique_rollout(home: Path, thread: str) -> Path | None:
    matches = (home / "sessions").glob(f"*/*/*/rollout-*{thread}.jsonl")
    path = next(matches, None)
    if next(matches, None) is not None:
        raise CloneUnknownError("clone_unknown: multiple rollouts name the same Codex thread")
    return path


def _source_rollout(home: Path, thread: str, *, ancestor: bool) -> Path | None:
    active = _unique_rollout(home, thread)
    sessions = home / "sessions"
    archived = home / "archived_sessions"
    matches = chain(
        (active,) if active is not None else (),
        sessions.glob(f"*/*/*/rollout-*{thread}.jsonl.zst"),
        archived.glob(f"rollout-*{thread}.jsonl"),
        archived.glob(f"rollout-*{thread}.jsonl.zst"),
    )
    path = next(matches, None)
    if next(matches, None) is not None:
        raise CloneUnknownError("clone_unknown: multiple rollouts name the same Codex source")
    return path if ancestor else active


def _compressed_source_header(
    path: Path, budget: int, cutoff: int
) -> tuple[dict[str, object], int]:
    with path.open("rb") as stream:
        packed = stream.read(budget)
    remaining = budget - len(packed)
    if remaining <= 0:
        raise CloneUnknownError("clone_unknown: compressed Codex ancestor exceeds the read budget")
    try:
        data = decode_zstd_record(packed, remaining)
    except ZstdError as exc:
        raise CloneUnknownError("clone_unknown: unreadable compressed Codex ancestor") from exc
    line_end = data.find(b"\n") + 1
    if not 0 < line_end <= cutoff <= len(data) or data[cutoff - 1 : cutoff] != b"\n":
        raise CloneUnknownError("clone_unknown: invalid compressed Codex history cutoff")
    return object_rows(data[:line_end])[0], remaining - len(data)


def _source_header(path: Path, budget: int, cutoff: int) -> tuple[dict[str, object], int]:
    if not path.is_file() or budget <= bool(cutoff):
        raise CloneUnknownError("clone_unknown: unreadable Codex source rollout")
    if path.suffix == ".zst":
        return _compressed_source_header(path, budget, cutoff)
    with path.open("rb") as stream:
        line = stream.readline(budget - bool(cutoff))
        if not line.endswith(b"\n"):
            raise CloneUnknownError("clone_unknown: incomplete or oversized Codex source header")
        if cutoff:
            _ = stream.seek(cutoff - 1)
            if cutoff < len(line) or stream.read(1) != b"\n":
                raise CloneUnknownError("clone_unknown: invalid Codex history cutoff")
    return object_rows(line)[0], budget - len(line) - bool(cutoff)


class _HistoryBase(BaseModel):
    model_config = ConfigDict(strict=True)
    thread_id: str
    end_ordinal_exclusive: int
    end_byte_offset: int


def fork_source_available(environ: Mapping[str, str], source: str) -> bool:
    home = codex_home(environ)
    seen: set[str] = set()
    remaining, cutoff = MAX_BLOCK_BYTES, 0
    # meiva:link base/lm/harness/docs/fork.md
    for _ in range(_MAX_SOURCE_ROLLOUTS):
        if source in seen or str(UUID(source)) != source:
            return False
        path = _source_rollout(home, source, ancestor=bool(seen))
        if path is None:
            return False
        header, remaining = _source_header(path, remaining, cutoff)
        base = _source_history_base(header, source, ancestor=bool(seen))
        if base is None:
            return True
        seen.add(source)
        source, cutoff = base.thread_id, base.end_byte_offset
    return False


def _source_history_base(
    header: dict[str, object], source: str, *, ancestor: bool
) -> _HistoryBase | None:
    payload = header.get("payload")
    if (
        header.get("type") != "session_meta"
        or not is_object_dict(payload)
        or payload.get("id") != source
        or payload.get("session_id") not in (None, source)
    ):
        raise CloneUnknownError("clone_unknown: Codex source header has another identity")
    base = payload.get("history_base")
    if (ancestor or base is not None) and payload.get("history_mode") != "paginated":
        raise CloneUnknownError("clone_unknown: Codex history references a non-paginated rollout")
    if base is None:
        return None
    link = _HistoryBase.model_validate(base)
    if not 0 < link.end_byte_offset <= MAX_CLONE_RECORD_BYTES or not (
        0 < link.end_ordinal_exclusive == header.get("ordinal")
    ):
        raise CloneUnknownError("clone_unknown: invalid Codex history reference")
    return link


def _child_rollout(home: Path, receipt: _ForkReceipt) -> Path | None:
    sessions = home / "sessions"
    if receipt.rollout is not None:
        reported = Path(receipt.rollout).resolve()
        if not reported.is_relative_to(sessions.resolve()) or not reported.name.endswith(
            f"{receipt.child}.jsonl"
        ):
            raise CloneUnknownError("clone_unknown: Codex rollout escaped its child placement")
        return reported if reported.is_file() else None
    return _unique_rollout(home, receipt.child)


def _rollout_floor(home: Path, context: ContextCut, receipt: _ForkReceipt) -> EffectFloor:
    child, source = context.child_session_id, context.source_session_id
    path = _child_rollout(home, receipt)
    mode = receipt.mode
    if path is None:
        if mode == "legacy":
            raise CloneUnknownError("clone_unknown: no Codex legacy rollout to anchor")
        return EffectFloor(source=f"rollout:{child}", end=0, anchor_digest=digest(b""))
    data = bounded_record(path)
    if data and not data.endswith(b"\n"):
        raise CloneUnknownError("clone_unknown: incomplete Codex child rollout row")
    lines = data.splitlines(keepends=True)
    header = _header_extent(lines, child=child, source=source)
    inherited = tuple(turn for turn, item in context.inherited_ids if not item)
    if mode == "legacy":
        parent = _unique_rollout(home, source)
        if parent is None or not lines:
            raise CloneUnknownError("clone_unknown: missing Codex legacy source or child rollout")
        end = len(lines[0]) + _legacy_extent(
            lines[1:], _legacy_source_rows(parent), inherited, source=source, child=child
        )
    else:
        end = header
    _verify_child_rows(data[end:].splitlines(keepends=True), frozenset(inherited), child=child)
    return EffectFloor(source=str(path), end=end, anchor_digest=digest(data[:end]))


def _header_extent(lines: list[bytes], *, child: str, source: str) -> int:
    if not lines:
        return 0
    meta = object_rows(lines[0])[0]
    payload = meta.get("payload")
    if (
        meta.get("type") != "session_meta"
        or not is_object_dict(payload)
        or payload.get("id") != child
        or payload.get("forked_from_id") != source
        or payload.get("session_id") not in (None, child)
    ):
        raise CloneUnknownError("clone_unknown: Codex child rollout header has another identity")
    end = len(lines[0])
    for line in lines[1:]:
        row = object_rows(line)[0]
        payload = row.get("payload")
        if not is_object_dict(payload) or not _settings(row, payload, child):
            break
        end += len(line)
    return end


async def clone_codex(
    call: Call,
    journal: CloneJournal,
    home: Path,
    origin: SessionRecord,
    *,
    version: str,
    on_created: Callable[[str], Awaitable[None]] | None = None,
) -> CloneEvidence:
    reserved = await asyncio.to_thread(journal.reserve)
    sealed = await asyncio.to_thread(journal.recover)
    if sealed is not None:
        return sealed
    receipt_path = journal.directory / "codex-receipt.json"
    if reserved:
        try:
            result = await call(*fork_thread_request(origin.session_id, cwd=journal.intent.cwd))
            receipt = _fork_child(result, origin.session_id)
        except Exception as exc:
            raise CloneUnknownError(f"clone_unknown: Codex fork was not verified: {exc}") from exc
        await asyncio.to_thread(
            write_text_atomic, receipt_path, receipt.model_dump_json(), sync_parent=True
        )
    else:
        try:
            receipt = _ForkReceipt.model_validate_json(
                await asyncio.to_thread(receipt_path.read_bytes)
            )
        except FileNotFoundError as exc:
            raise CloneUnknownError(
                "clone_unknown: no receipt for the original Codex clone"
            ) from exc
    child = receipt.child
    history = await _history(call, child)
    parent = await _history(call, origin.session_id)
    context = _context(
        parent, history, source_id=origin.session_id, child_id=child, version=version
    )
    floor = await asyncio.to_thread(_rollout_floor, home, context, receipt)
    evidence = CloneEvidence(context=context, effect_floor=floor)
    if reserved and on_created is not None:
        await on_created(child)
    await asyncio.to_thread(journal.seal, evidence)
    return evidence
