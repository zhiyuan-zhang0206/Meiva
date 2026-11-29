"""Read Codex thread inheritance and independently anchor the child's rollout."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

from base.host.atomic_io import write_text_atomic
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.lm.harness.codex.frames import JsonObject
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

Call = Callable[[str, JsonObject], Awaitable[JsonObject]]
_PAGE_SIZE = 32
_MAX_PAGES = 512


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
    )


def _legacy_extent(
    lines: list[bytes], inherited: frozenset[str], *, source: str, child: str
) -> int:
    extent = 0
    lineage: set[str] = set()
    next_source: object = source
    for line in lines:
        row = object_rows(line)[0]
        payload = row.get("payload")
        if not is_object_dict(payload):
            break
        if _settings(row, payload, child) and lineage:
            return extent + len(line)
        if row.get("type") == "session_meta":
            if (
                not isinstance(next_source, str)
                or payload.get("id") != next_source
                or next_source in lineage
            ):
                break
            lineage.add(next_source)
            next_source = payload.get("forked_from_id")
        elif not lineage or not _inherited_row(row, payload, lineage, inherited):
            break
        extent += len(line)
    raise CloneUnknownError("clone_unknown: no exact Codex legacy rollout boundary")


def _inherited_row(
    row: dict[str, object],
    payload: dict[str, object],
    lineage: set[str],
    inherited: frozenset[str],
) -> bool:
    for key in ("thread_id", "session_id"):
        value = payload.get(key)
        if value is not None and (not isinstance(value, str) or value not in lineage):
            return False
    turn = payload.get("turn_id")
    if row.get("type") == "token_usage_record":
        thread = payload.get("thread_id")
        return (
            isinstance(thread, str)
            and thread in lineage
            and isinstance(turn, str)
            and turn in inherited
        )
    if turn is not None:
        return isinstance(turn, str) and turn in inherited
    return row.get("type") in ("response_item", "world_state", "compacted") or (
        row.get("type") == "event_msg"
        and payload.get("type")
        in (
            "thread_settings_applied",
            "token_count",
            "turn_aborted",
        )
    )


def _child_rollout(home: Path, receipt: _ForkReceipt) -> Path | None:
    sessions = home / "sessions"
    if receipt.rollout is not None:
        reported = Path(receipt.rollout).resolve()
        if not reported.is_relative_to(sessions.resolve()) or not reported.name.endswith(
            f"{receipt.child}.jsonl"
        ):
            raise CloneUnknownError("clone_unknown: Codex rollout escaped its child placement")
        return reported if reported.is_file() else None
    matches = list(sessions.glob(f"*/*/*/rollout-*{receipt.child}.jsonl"))
    if len(matches) > 1:
        raise CloneUnknownError("clone_unknown: multiple rollouts name the same Codex child")
    return matches[0] if matches else None


def _rollout_floor(home: Path, context: ContextCut, receipt: _ForkReceipt) -> EffectFloor:
    child, source = context.child_session_id, context.source_session_id
    path = _child_rollout(home, receipt)
    mode = receipt.mode
    if path is None:
        if mode == "legacy":
            raise CloneUnknownError("clone_unknown: no Codex legacy rollout to anchor")
        return EffectFloor(source=f"rollout:{child}", end=0, anchor_digest=digest(b""))
    data = bounded_record(path)
    complete = data[: data.rfind(b"\n") + 1]
    lines = complete.splitlines(keepends=True)
    end = _header_extent(lines, child=child, source=source)
    if mode == "legacy":
        if not lines:
            raise CloneUnknownError("clone_unknown: incomplete Codex legacy rollout")
        end = len(lines[0])
        inherited = frozenset(turn for turn, item in context.inherited_ids if not item)
        end += _legacy_extent(lines[1:], inherited, source=source, child=child)
    return EffectFloor(source=str(path), end=end, anchor_digest=digest(complete[:end]))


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
    await asyncio.to_thread(journal.seal, evidence)
    return evidence
