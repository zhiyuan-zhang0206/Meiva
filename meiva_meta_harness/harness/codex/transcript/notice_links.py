from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import replace

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from meiva_meta_harness.harness.session.transcript.entries import (
    AnyEntry,
    Notice,
    ToolCall,
    ToolResult,
    ToolStatus,
)


class NoticeLinks:
    def __init__(self) -> None:
        self._calls: dict[str, str] = {}
        self._pending: dict[str, dict[str, Notice]] = {}

    def entries(self, rows: Iterable[list[AnyEntry]]) -> list[AnyEntry]:
        entries: list[AnyEntry] = []
        notices: dict[str, tuple[int, Notice]] = {}
        for row in rows:
            for entry in self._link_row(row):
                if isinstance(entry, Notice):
                    if (earlier := notices.get(entry.key)) is not None:
                        index, first = earlier
                        if first.call_id is None and entry.call_id is not None:
                            linked = replace(first, call_id=entry.call_id)
                            entries[index] = linked
                            notices[entry.key] = (index, linked)
                        continue
                    notices[entry.key] = (len(entries), entry)
                entries.append(entry)
        return entries

    def _link_row(self, row: list[AnyEntry]) -> Iterable[AnyEntry]:
        for entry in row:
            yield self._link_notice(entry) if isinstance(entry, Notice) else entry
        for child, call_id in _spawn_receivers(row):
            owner = self._calls.setdefault(child, call_id)
            for notice in self._pending.pop(child, {}).values():
                yield replace(notice, call_id=owner)

    def seed_spawns(self, rows: Iterable[list[AnyEntry]]) -> None:
        for row in rows:
            for child, call_id in _spawn_receivers(row):
                _ = self._calls.setdefault(child, call_id)

    def _link_notice(self, notice: Notice) -> Notice:
        child = _sender(notice.text)
        if child is None:
            return notice
        if (call := self._calls.get(child)) is not None:
            return replace(notice, call_id=call)
        return self._pending.setdefault(child, {}).setdefault(notice.key, notice)


def _spawn_receivers(row: list[AnyEntry]) -> Iterable[tuple[str, str]]:
    match row:
        case [ToolCall(name="spawnAgent") as call, ToolResult(status=ToolStatus.OK)]:
            receivers = call.tool_input.get("receivers")
            if is_object_list(receivers):
                for child in receivers:
                    if isinstance(child, str) and child:
                        yield child, call.call_id
        case _:
            pass


def _sender(body: str) -> str | None:
    try:
        payload = object_of(json.loads, body)
    except ValueError:
        return None
    sender = payload.get("agent_path") if is_object_dict(payload) else None
    return sender if isinstance(sender, str) and sender else None
