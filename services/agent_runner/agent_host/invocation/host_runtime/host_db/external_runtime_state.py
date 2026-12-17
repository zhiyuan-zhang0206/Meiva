from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import Mapping, Sequence
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Final

from base.api_contracts.agent_contract import Harness
from base.host.boundary.json_values import is_object_dict, is_object_list
from services.agent_runner.agent_host.invocation.host_schedules.store import (
    format_instant,
    read_schedules,
)

from .external_agents import (
    ExternalAgentRecord,
    ExternalAgentStore,
    ExternalInboxItem,
    ExternalReplyItem,
)
from .external_work_steps import ExternalWorkStepItem, utc_iso_or_none
from .outbox import append_sync_event

_VALID_STATUSES: Final[frozenset[str]] = frozenset({"online", "running", "idling"})
_VALID_SUBAGENT_STATUSES: Final[frozenset[str]] = frozenset({"running", "idling"})
_LIVE_HARNESS_VALUES: Final[frozenset[str]] = frozenset(h.value for h in Harness)


def _normalize_subagent_entry(raw: Mapping[str, object]) -> dict[str, object]:
    raw_id = raw.get("external_id")
    if not isinstance(raw_id, str) or not raw_id.strip():
        raise ValueError("subagent external_id must be a non-empty string")
    external_id = raw_id.strip()[:128]
    raw_status = raw.get("status")
    if not isinstance(raw_status, str) or raw_status.strip() not in _VALID_SUBAGENT_STATUSES:
        raise ValueError(f"Invalid subagent status: {raw_status!r}")
    status = raw_status.strip()
    out: dict[str, object] = {"external_id": external_id, "status": status}
    raw_label = raw.get("label")
    if isinstance(raw_label, str) and raw_label.strip():
        out["label"] = raw_label.strip()[:256]
    for ts_key in ("started_at", "last_active_at"):
        raw_ts = raw.get(ts_key)
        if isinstance(raw_ts, str) and (iso := utc_iso_or_none(raw_ts)) is not None:
            out[ts_key] = iso
    raw_workers = raw.get("active_workers_count", 0)
    if isinstance(raw_workers, int) and not isinstance(raw_workers, bool) and raw_workers > 0:
        out["active_workers_count"] = raw_workers
    return out


def _normalize_subagents(subagents: Sequence[Mapping[str, object]]) -> list[dict[str, object]]:
    by_id: dict[str, dict[str, object]] = {}
    for entry in subagents:
        normalized = _normalize_subagent_entry(entry)
        by_id[str(normalized["external_id"])] = normalized
    return list(by_id.values())


def update_external_runtime_state(
    conn: sqlite3.Connection,
    store: ExternalAgentStore,
    *,
    agent_uuid: str,
    status: str | None,
    subagents: Sequence[Mapping[str, object]] | None,
    now: str,
) -> ExternalAgentRecord:
    current = store.get_by_uuid(conn, agent_uuid)
    if current is None:
        raise LookupError(f"Unknown external agent UUID: {agent_uuid}")
    next_status = current.status
    if status is not None:
        cleaned = status.strip()
        if cleaned not in _VALID_STATUSES:
            raise ValueError(f"Invalid external agent status: {status!r}")
        next_status = cleaned
    next_meta = dict(current.metadata)
    if subagents is not None:
        next_meta["subagents"] = _normalize_subagents(subagents)
    meta_json = json.dumps(next_meta, separators=(",", ":"), sort_keys=True)
    _ = conn.execute(
        """
        UPDATE external_agents
        SET status = ?, last_seen_at = ?, metadata_json = ?
        WHERE uuid = ?
        """,
        (next_status, now, meta_json, agent_uuid),
    )
    updated = store.get_by_uuid(conn, agent_uuid)
    if updated is None:
        raise RuntimeError("External agent disappeared after runtime state update")
    _ = append_sync_event(
        conn,
        kind="external_agent",
        entity_key=updated.uuid,
        payload={
            "alias": updated.alias,
            "uuid": updated.uuid,
            "client_name": updated.client_name,
            "label": updated.label,
            "harness": updated.harness,
            "connected_host": updated.connected_host,
            "status": updated.status,
            "last_seen_at": updated.last_seen_at,
            "created_at": updated.created_at,
            "metadata_json": meta_json,
        },
        updated_at=now,
        compact_entity=True,
    )
    return updated


def _subagent_sort_key(item: Mapping[str, object]) -> tuple[bool, float, str]:
    recent_raw = item.get("last_active_at") or item.get("started_at")
    recent_ts = float("-inf")
    if isinstance(recent_raw, str):
        try:
            recent_ts = datetime.fromisoformat(recent_raw.replace("Z", "+00:00")).timestamp()
        except ValueError:
            recent_ts = float("-inf")
    return (
        item.get("status") == "running",
        recent_ts,
        str(item.get("external_id") or ""),
    )


def _project_subagent_row(
    raw: Mapping[str, object],
    *,
    harness: str,
    connected_host: str,
) -> dict[str, object] | None:
    raw_id = raw.get("external_id")
    raw_status = raw.get("status")
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    if not isinstance(raw_status, str) or raw_status not in _VALID_SUBAGENT_STATUSES:
        return None
    raw_workers = raw.get("active_workers_count", 0)
    workers_count = (
        raw_workers
        if isinstance(raw_workers, int) and not isinstance(raw_workers, bool) and raw_workers >= 0
        else 0
    )
    if raw_status != "running" and workers_count <= 0:
        return None
    raw_label = raw.get("label")
    raw_started = raw.get("started_at")
    raw_last_active = raw.get("last_active_at")
    return {
        "source": "harness",
        "agent": None,
        "external_id": raw_id.strip()[:128],
        "alias": None,
        "label": raw_label.strip()[:256]
        if isinstance(raw_label, str) and raw_label.strip()
        else None,
        "status": raw_status,
        "harness": harness,
        "node": connected_host,
        "model": None,
        "started_at": utc_iso_or_none(raw_started) if isinstance(raw_started, str) else None,
        "last_active_at": utc_iso_or_none(raw_last_active)
        if isinstance(raw_last_active, str)
        else None,
        "display_to_user": False,
        "active_shells_count": 0,
        "active_schedules_count": 0,
        "active_workers_count": workers_count,
    }


def project_external_subagents(ext: ExternalAgentRecord) -> tuple[bool, list[dict[str, object]]]:
    if "subagents" not in ext.metadata:
        return False, []
    raw_list = ext.metadata.get("subagents")
    if not is_object_list(raw_list):
        return True, []
    harness = ext.harness if ext.harness in _LIVE_HARNESS_VALUES else Harness.MEIVA.value
    active = [
        projected
        for raw in raw_list
        if is_object_dict(raw)
        and (
            projected := _project_subagent_row(
                raw, harness=harness, connected_host=ext.connected_host
            )
        )
        is not None
    ]
    active.sort(key=_subagent_sort_key, reverse=True)
    return True, active


def active_running_inbox_id(
    conn: sqlite3.Connection,
    store: ExternalAgentStore,
    agent_uuid: str,
    inbox_items: Sequence[ExternalInboxItem],
    reply_items: Sequence[ExternalReplyItem],
    unlinked_steps: Sequence[Sequence[ExternalWorkStepItem]],
) -> int | None:
    if not inbox_items:
        return None
    ext = store.get_by_uuid(conn, agent_uuid)
    if ext is None or ext.status != "running":
        return None
    if any(any(step.activity_pending is True for step in group) for group in unlinked_steps):
        return None
    latest = inbox_items[-1]
    if latest.acked_at is None:
        return None
    if any(rep.inbox_id == latest.id or rep.created_at > latest.created_at for rep in reply_items):
        return None
    return latest.id


def build_external_roster_rows(
    store: ExternalAgentStore, conn: sqlite3.Connection, *, live: bool
) -> list[dict[str, object]]:
    schedules_by_agent: dict[str, list[dict[str, object]]] = {}
    for sched in read_schedules(conn):
        if sched.enabled and sched.target_agent_uuid is not None:
            schedules_by_agent.setdefault(sched.target_agent_uuid, []).append(
                {
                    "source": "platform",
                    "id": sched.id,
                    "external_id": None,
                    "name": sched.name,
                    "status": "scheduled",
                    "trigger_kind": sched.trigger.kind,
                    "cron_expr": sched.trigger.cron_expr,
                    "interval_seconds": sched.trigger.interval_seconds,
                    "timezone": sched.trigger.timezone,
                    "run_at": None
                    if sched.trigger.run_at is None
                    else format_instant(sched.trigger.run_at),
                    "next_launch_at": None
                    if sched.next_fire_at is None
                    else format_instant(sched.next_fire_at),
                }
            )
    rows: list[dict[str, object]] = []
    for ext in store.list_agents(conn):
        trimmed_label = ext.label.strip()[:256]
        status = ext.status if ext.status in {"online", "running", "idling"} else "online"
        chat_view = store.read_chat_view(conn, ext.uuid)
        ext_schedules = schedules_by_agent.get(ext.uuid, [])
        has_subagents, ext_subagents = project_external_subagents(ext)
        row: dict[str, object] = {
            "agent": ext.uuid,
            "generation": 0,
            "harness": ext.harness,
            "node": ext.connected_host,
            "alias": str(ext.alias) if live else ext.alias,
            "kind": "external",
            "status": status,
            "client_name": ext.client_name,
            "last_seen_at": ext.last_seen_at,
            "chat_view": chat_view.model_dump(mode="json"),
            "label": trimmed_label if trimmed_label else None,
            "active_schedules": ext_schedules,
            "active_schedules_count": len(ext_schedules),
            "capabilities": {
                "submit": True,
                "stop": False,
                "answer_questions": True,
                "set_chat_visibility": True,
                "advance_chat_seen": True,
                "mark_chat_unread": True,
                "clear_chat_unread": True,
            },
        }
        if has_subagents:
            row["active_workers_count"] = len(ext_subagents)
            row["subagents"] = ext_subagents
        rows.append(row)
    return rows


class HostRuntimeStateMixin:
    __slots__ = ()
    store: ExternalAgentStore

    def open_db(self, *, read_only: bool = False) -> AbstractContextManager[sqlite3.Connection]: ...
    def now_iso(self) -> str: ...
    def _notify_watch(self, agent_uuid: str) -> None: ...

    async def report_runtime_state(
        self,
        agent_uuid: str,
        *,
        status: str | None = None,
        subagents: Sequence[Mapping[str, object]] | None = None,
    ) -> dict[str, object]:
        def run() -> tuple[ExternalAgentRecord, int]:
            with self.open_db() as conn:
                updated = update_external_runtime_state(
                    conn,
                    self.store,
                    agent_uuid=agent_uuid,
                    status=status,
                    subagents=subagents,
                    now=self.now_iso(),
                )
            raw_subs = updated.metadata.get("subagents")
            count = len(raw_subs) if is_object_list(raw_subs) else 0
            return updated, count

        updated, subagents_count = await asyncio.to_thread(run)
        self._notify_watch(updated.uuid)
        return {
            "agent_alias": updated.alias,
            "agent_uuid": updated.uuid,
            "status": updated.status,
            "subagents_count": subagents_count,
            "last_seen_at": updated.last_seen_at,
        }
