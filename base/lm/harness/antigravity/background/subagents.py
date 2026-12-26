from __future__ import annotations

import json
import re
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace

from base.api_contracts.harness.arp.events import ToolResult, ToolUse
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_sequence
from base.lm.harness.antigravity.subagents import INVOKE_SUBAGENT, Child, parse_child
from base.lm.harness.antigravity.trajectory import DescendantSnapshot
from base.lm.harness.session import BackgroundItem, BackgroundKind, describe

MANAGE_SUBAGENTS = "manage_subagents"
SEND_MESSAGE = "send_message"
_CREATE_RESULT = "Created the following subagent"

# meiva:link base/lm/harness/antigravity/docs/antigravity.md
SUBAGENT_SILENCE_SECONDS = 7200.0
_ACTIVE_SUBAGENT_STATES = frozenset({"running", "waiting_for_dependents"})
_KILLED_REMEMBERED = 256
_LABEL_LIMIT = 120
_NO_SUBAGENTS_RE = re.compile(r"(?:you have 0 active subagent|no active subagent)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class TrackedSubagent:
    conversation_id: str
    label: str
    active: bool
    until: float
    below_count: int = 0
    awaiting_descendants: bool = False
    working: bool = False
    has_live_schedule: bool = False
    has_live_background: bool = False
    below: tuple[BackgroundItem, ...] = ()
    started_at: float | None = None


@dataclass(frozen=True, slots=True)
class _ChildSignals:
    desc_count: int
    is_direct_active: bool
    is_working: bool
    has_schedule: bool
    has_background: bool
    below: tuple[BackgroundItem, ...]


def _resolve_reconcile_inputs(
    snapshot: DescendantSnapshot | Mapping[str, int],
    active_direct: Collection[str],
) -> tuple[Mapping[str, int], set[str], set[str], set[str], set[str], list[str]]:
    if isinstance(snapshot, DescendantSnapshot):
        counts = snapshot.active_descendants
        active_set = set(snapshot.active_direct) | set(active_direct)
        working_set = set(snapshot.working_direct)
        schedule_set = set(snapshot.schedule_direct)
        background_set = set(snapshot.background_direct)
        candidates = list(
            dict.fromkeys(
                (*counts.keys(), *active_set, *working_set, *schedule_set, *background_set)
            )
        )
        return counts, active_set, working_set, schedule_set, background_set, candidates
    counts = snapshot
    active_set = set(active_direct)
    candidates = list(dict.fromkeys((*counts.keys(), *active_set)))
    return counts, active_set, set(active_set), set(), set(), candidates


@dataclass(frozen=True, slots=True)
class _PendingSubagentCall:
    tool_use_id: str
    name: str
    params: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class BackgroundSubagents:
    calls: tuple[_PendingSubagentCall, ...] = ()
    entries: tuple[TrackedSubagent, ...] = ()
    killed_ids: tuple[str, ...] = ()
    silence_seconds: float = SUBAGENT_SILENCE_SECONDS

    def cleared(self) -> BackgroundSubagents:
        return BackgroundSubagents(silence_seconds=self.silence_seconds)

    def observe_tool(
        self,
        event: ToolUse | ToolResult,
        *,
        now: float,
        child_label: Callable[[str], str | None] | None = None,
    ) -> BackgroundSubagents:
        if isinstance(event, ToolUse):
            return self.tool_used(event.tool_use_id, event.name, event.tool_input)
        return self.tool_returned(
            event.tool_use_id,
            is_error=event.is_error,
            now=now,
            content=event.content,
            child_label=child_label,
        )

    def tool_used(
        self, tool_use_id: str, name: str, params: Mapping[str, object]
    ) -> BackgroundSubagents:
        if name not in (INVOKE_SUBAGENT, MANAGE_SUBAGENTS, SEND_MESSAGE):
            return self
        rest = tuple(call for call in self.calls if call.tool_use_id != tool_use_id)
        return replace(self, calls=(*rest, _PendingSubagentCall(tool_use_id, name, dict(params))))

    def tool_returned(
        self,
        tool_use_id: str,
        *,
        is_error: bool,
        now: float,
        content: str = "",
        child_label: Callable[[str], str | None] | None = None,
    ) -> BackgroundSubagents:
        call = next((entry for entry in self.calls if entry.tool_use_id == tool_use_id), None)
        if call is None:
            return self
        state = replace(
            self, calls=tuple(entry for entry in self.calls if entry.tool_use_id != tool_use_id)
        )
        if is_error:
            return state
        if call.name == INVOKE_SUBAGENT:
            return state._finish_invoke(call.params, content, now=now, child_label=child_label)
        if call.name == SEND_MESSAGE:
            return state._finish_send_message(call.params, now=now, child_label=child_label)
        return state._finish_manage_subagents(
            call.params, content, now=now, child_label=child_label
        )

    def observe_notice(self, sender: str, *, now: float | None = None) -> BackgroundSubagents:
        existing = self._by_id(sender)
        if existing is None or not existing.active:
            return self
        if existing.below_count > 0:
            until = (
                max(existing.until, now + self.silence_seconds)
                if now is not None
                else existing.until
            )
            updated = replace(existing, active=True, until=until, awaiting_descendants=True)
            return self if updated == existing else self._upsert(updated)
        return self._upsert(
            replace(
                existing,
                active=False,
                until=0.0,
                awaiting_descendants=False,
                working=False,
                has_live_schedule=False,
                has_live_background=False,
            )
        )

    def _reconcile_entry(
        self,
        entry: TrackedSubagent,
        signals: _ChildSignals,
        *,
        now: float,
    ) -> TrackedSubagent:
        if signals.desc_count > 0 or signals.is_direct_active:
            until = (
                now + self.silence_seconds
                if not entry.active
                else (
                    max(entry.until, now + self.silence_seconds)
                    if entry.until <= now + self.silence_seconds / 2
                    else entry.until
                )
            )
            return replace(
                entry,
                active=True,
                until=until,
                below_count=signals.desc_count,
                below=signals.below,
                awaiting_descendants=True if not entry.active else entry.awaiting_descendants,
                working=signals.is_working,
                has_live_schedule=signals.has_schedule,
                has_live_background=signals.has_background,
                started_at=entry.started_at if entry.started_at is not None else now,
            )
        if entry.awaiting_descendants:
            return replace(
                entry,
                active=False,
                until=0.0,
                below_count=0,
                below=(),
                awaiting_descendants=False,
                working=False,
                has_live_schedule=False,
                has_live_background=False,
            )
        return replace(
            entry,
            below_count=0,
            below=(),
            working=False,
            has_live_schedule=False,
            has_live_background=False,
        )

    def reconcile_descendants(
        self,
        snapshot: DescendantSnapshot | Mapping[str, int],
        active_direct: Collection[str] = (),
        *,
        now: float,
        child_label: Callable[[str], str | None] | None = None,
    ) -> BackgroundSubagents:
        counts, active_set, working_set, schedule_set, background_set, candidates = (
            _resolve_reconcile_inputs(snapshot, active_direct)
        )

        def signals_for(cid: str) -> _ChildSignals:
            is_working = cid in working_set
            has_schedule = cid in schedule_set
            has_background = cid in background_set
            return _ChildSignals(
                desc_count=max(0, counts.get(cid, 0)),
                is_direct_active=(
                    cid in active_set or is_working or has_schedule or has_background
                ),
                is_working=is_working,
                has_schedule=has_schedule,
                has_background=has_background,
                below=below.get(cid, ()),
            )

        below: Mapping[str, tuple[BackgroundItem, ...]] = (
            snapshot.below if isinstance(snapshot, DescendantSnapshot) else {}
        )
        known_ids = {entry.conversation_id for entry in self.entries}
        updated = [
            self._reconcile_entry(entry, signals_for(entry.conversation_id), now=now)
            for entry in self.entries
        ]
        for cid in candidates:
            if not cid or cid in known_ids or cid in self.killed_ids:
                continue
            signals = signals_for(cid)
            if not (signals.is_direct_active or signals.desc_count > 0):
                continue
            role = child_label(cid) if child_label is not None else None
            updated.append(
                TrackedSubagent(
                    conversation_id=cid,
                    label=_format_subagent_label(role),
                    active=True,
                    until=now + self.silence_seconds,
                    below_count=signals.desc_count,
                    below=signals.below,
                    awaiting_descendants=True,
                    working=signals.is_working,
                    has_live_schedule=signals.has_schedule,
                    has_live_background=signals.has_background,
                    started_at=now,
                )
            )
        ordered = tuple(updated)
        return self if ordered == self.entries else replace(self, entries=ordered)

    def prune(self, now: float) -> BackgroundSubagents:
        changed = False
        updated: list[TrackedSubagent] = []
        for entry in self.entries:
            if entry.active and entry.until <= now:
                updated.append(
                    replace(
                        entry,
                        active=False,
                        until=0.0,
                        below_count=0,
                        below=(),
                        awaiting_descendants=False,
                        working=False,
                        has_live_schedule=False,
                        has_live_background=False,
                    )
                )
                changed = True
            else:
                updated.append(entry)
        return replace(self, entries=tuple(updated)) if changed else self

    def pending_at(self, now: float) -> tuple[BackgroundItem, ...]:
        items: list[BackgroundItem] = []
        for entry in self.entries:
            if not (entry.active and entry.until > now):
                continue
            cid = entry.conversation_id
            items.append(
                BackgroundItem(
                    BackgroundKind.AGENT,
                    entry.label,
                    until=entry.until,
                    item_id=cid,
                    started_at=entry.started_at,
                    working=entry.working,
                )
            )
            items.extend(entry.below)
            if not entry.working and not entry.below:
                items.append(replace(DescendantSnapshot.waiting_item(cid), until=entry.until))
        return tuple(items)

    def _finish_invoke(
        self,
        params: Mapping[str, object],
        content: str,
        *,
        now: float,
        child_label: Callable[[str], str | None] | None,
    ) -> BackgroundSubagents:
        child = _parse_spawn_result(content)
        if child is None or child.conversation_id in self.killed_ids:
            return self
        cid = child.conversation_id
        role = (
            _param_str(params, "role")
            or _param_str(params, "typename")
            or child.label
            or (child_label(cid) if child_label is not None else None)
        )
        label = _format_subagent_label(role)
        existing = self._by_id(cid)
        if existing is not None:
            started_at = existing.started_at if existing.started_at is not None else now
            new_label = (
                label if role and existing.label == _format_subagent_label(None) else existing.label
            )
            if new_label != existing.label or started_at != existing.started_at:
                return self._upsert(replace(existing, label=new_label, started_at=started_at))
            return self
        return self._upsert(
            TrackedSubagent(
                conversation_id=cid,
                label=label,
                active=True,
                until=now + self.silence_seconds,
                working=True,
                started_at=now,
            )
        )

    def _finish_send_message(
        self,
        params: Mapping[str, object],
        *,
        now: float,
        child_label: Callable[[str], str | None] | None,
    ) -> BackgroundSubagents:
        recipient = _param_str(params, "recipient")
        if not recipient or recipient in self.killed_ids:
            return self
        existing = self._by_id(recipient)
        if existing is not None:
            return self._upsert(
                replace(
                    existing,
                    active=True,
                    until=now + self.silence_seconds,
                    awaiting_descendants=False,
                    working=True,
                    started_at=existing.started_at if existing.started_at is not None else now,
                )
            )
        role = child_label(recipient) if child_label is not None else None
        return self._upsert(
            TrackedSubagent(
                conversation_id=recipient,
                label=_format_subagent_label(role),
                active=True,
                until=now + self.silence_seconds,
                working=True,
                started_at=now,
            )
        )

    def _finish_manage_subagents(
        self,
        params: Mapping[str, object],
        content: str,
        *,
        now: float,
        child_label: Callable[[str], str | None] | None,
    ) -> BackgroundSubagents:
        action = _param_str(params, "action").lower()
        if action == "kill_all":
            return self._kill_ids({entry.conversation_id for entry in self.entries})
        if action == "kill":
            return self._kill_ids(_conversation_ids_param(params))
        if action == "list":
            return self._reconcile_list(content, now=now, child_label=child_label)
        return self

    def _reconcile_list(
        self,
        content: str,
        *,
        now: float,
        child_label: Callable[[str], str | None] | None,
    ) -> BackgroundSubagents:
        body = _strip_stamps(content)
        if _NO_SUBAGENTS_RE.search(body):
            return replace(self, entries=()) if self.entries else self
        parsed = _parse_json_list(body)
        if parsed is None:
            return self
        existing_map = {entry.conversation_id: entry for entry in self.entries}
        reconciled: list[TrackedSubagent] = []
        seen: set[str] = set()
        for raw in parsed:
            tracked = self._parse_list_entry(
                raw, existing_map, seen, now=now, child_label=child_label
            )
            if tracked is not None:
                seen.add(tracked.conversation_id)
                reconciled.append(tracked)
        ordered = tuple(reconciled)
        return self if ordered == self.entries else replace(self, entries=ordered)

    def _parse_list_entry(
        self,
        raw: object,
        existing_map: Mapping[str, TrackedSubagent],
        seen: set[str],
        *,
        now: float,
        child_label: Callable[[str], str | None] | None,
    ) -> TrackedSubagent | None:
        if not is_object_dict(raw):
            return None
        cid = raw.get("conversationId")
        if not isinstance(cid, str) or not cid or cid in seen or cid in self.killed_ids:
            return None
        existing = existing_map.get(cid)
        label = _resolve_list_label(raw, cid, existing, child_label)
        return _build_list_entry(cid, label, raw.get("state"), existing, now, self.silence_seconds)

    def _by_id(self, conversation_id: str) -> TrackedSubagent | None:
        return next(
            (entry for entry in self.entries if entry.conversation_id == conversation_id), None
        )

    def _upsert(self, item: TrackedSubagent) -> BackgroundSubagents:
        rest = tuple(
            entry for entry in self.entries if entry.conversation_id != item.conversation_id
        )
        return replace(self, entries=(*rest, item))

    def _kill_ids(self, targets: set[str]) -> BackgroundSubagents:
        ids = {cid for cid in targets if cid}
        if not ids:
            return self
        kept = tuple(entry for entry in self.entries if entry.conversation_id not in ids)
        rest_killed = tuple(cid for cid in self.killed_ids if cid not in ids)
        killed = (*rest_killed, *sorted(ids))[-_KILLED_REMEMBERED:]
        if len(kept) == len(self.entries) and killed == self.killed_ids:
            return self
        return replace(self, entries=kept, killed_ids=killed)


def _keep_started_at(
    existing: TrackedSubagent | None, now: float, *, active: bool = True
) -> float | None:
    if existing is not None and existing.started_at is not None:
        return existing.started_at
    return now if active else None


def _build_list_entry(
    cid: str,
    label: str,
    state_val: object,
    existing: TrackedSubagent | None,
    now: float,
    silence_seconds: float,
) -> TrackedSubagent:
    state_norm = state_val.strip().lower() if isinstance(state_val, str) else ""
    is_active = state_norm in _ACTIVE_SUBAGENT_STATES
    desc_count = existing.below_count if existing is not None else 0
    has_schedule = existing.has_live_schedule if (is_active and existing is not None) else False
    has_background = existing.has_live_background if (is_active and existing is not None) else False
    if state_norm == "waiting_for_dependents" and desc_count == 0 and not has_schedule:
        has_background = True
    effective_active = is_active or desc_count > 0
    awaiting = False if is_active else (existing.awaiting_descendants if existing else False)
    return TrackedSubagent(
        conversation_id=cid,
        label=label,
        active=effective_active,
        until=now + silence_seconds if effective_active else 0.0,
        below_count=desc_count,
        awaiting_descendants=awaiting,
        working=state_norm == "running",
        has_live_schedule=has_schedule,
        has_live_background=has_background,
        started_at=_keep_started_at(existing, now, active=effective_active),
    )


def _strip_stamps(content: str) -> str:
    lines = content.splitlines()
    start = 0
    while start < len(lines) and lines[start].startswith(("Created At:", "Completed At:")):
        start += 1
    return "\n".join(lines[start:]).strip()


def _parse_spawn_result(content: str) -> Child | None:
    body = _strip_stamps(content)
    if body.startswith(_CREATE_RESULT + ":"):
        body = body.removeprefix(_CREATE_RESULT + ":").lstrip()
    start = body.find("{")
    if start == -1:
        return None
    try:
        raw = object_sequence(json.JSONDecoder().raw_decode(body[start:]))[0]
    except ValueError:
        return None
    return parse_child(raw)


def _resolve_list_label(
    raw: Mapping[str, object],
    cid: str,
    existing: TrackedSubagent | None,
    child_label: Callable[[str], str | None] | None,
) -> str:
    role = _first_nonempty_str(raw, ("role", "type", "typeName")) or (
        child_label(cid) if child_label is not None else None
    )
    if role:
        return _format_subagent_label(role)
    return existing.label if existing is not None else _format_subagent_label(None)


def _format_subagent_label(role: str | None) -> str:
    name = role.strip() if isinstance(role, str) and role.strip() else "sub-agent"
    return describe(name, limit=_LABEL_LIMIT)


def _param_str(params: Mapping[str, object], lower_name: str) -> str:
    for key, value in params.items():
        if key.lower() != lower_name or not isinstance(value, str):
            continue
        stripped = value.strip()
        if len(stripped) >= 2 and stripped[0] == '"' and stripped[-1] == '"':
            try:
                decoded = object_sequence([json.loads(stripped)])[0]
            except ValueError:
                return stripped
            if isinstance(decoded, str):
                return decoded.strip()
        return stripped
    return ""


def _first_nonempty_str(mapping: Mapping[str, object], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = mapping.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _conversation_ids_param(params: Mapping[str, object]) -> set[str]:
    for key, value in params.items():
        if key.lower() != "conversationids":
            continue
        if is_object_list(value):
            return {item.strip() for item in value if isinstance(item, str) and item.strip()}
        if isinstance(value, str):
            try:
                decoded = object_sequence([json.loads(value)])[0]
            except ValueError:
                return set()
            if is_object_list(decoded):
                return {item.strip() for item in decoded if isinstance(item, str) and item.strip()}
    return set()


def _parse_json_list(body: str) -> list[object] | None:
    start = body.find("[")
    if start == -1:
        return None
    try:
        raw = object_sequence(json.JSONDecoder().raw_decode(body[start:]))[0]
    except ValueError:
        return None
    return raw if is_object_list(raw) else None
