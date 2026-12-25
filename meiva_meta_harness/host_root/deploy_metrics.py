"""Local deploy timing and downtime persistence and structured logs for `meiva-root`."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime

from base.host.boundary.json_values import is_object_dict
from meiva_meta_harness.host_deploy import (
    HostLayout,
    LastStopRecord,
    build_cross_step_downtime,
    clear_last_stop,
    format_utc_iso,
    merge_deploy_status_fields,
    read_deploy_status,
    wall_elapsed_seconds,
    write_last_stop,
    write_text_atomic,
)

_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class DrainOutcome:
    """Structured result of asking a running Host to quiesce before stop."""

    degraded: tuple[str, ...] = ()
    quiesced: bool = False
    started_at: datetime | None = None
    elapsed_s: float | None = None
    drained: bool | None = None
    remaining_turns: int | None = None


def _summarize_quiesce(
    drain_outcomes: list[DrainOutcome],
) -> tuple[datetime | None, float | None, bool | None, int | None]:
    starts: list[datetime] = []
    elapsed: list[float] = []
    drained_vals: list[bool] = []
    remaining_vals: list[int] = []
    for item in drain_outcomes:
        if not item.quiesced:
            continue
        if item.started_at is not None:
            starts.append(item.started_at)
        if item.elapsed_s is not None:
            elapsed.append(item.elapsed_s)
        if item.drained is not None:
            drained_vals.append(item.drained)
        if item.remaining_turns is not None:
            remaining_vals.append(item.remaining_turns)
    return (
        min(starts) if starts else None,
        round(sum(elapsed), 3) if elapsed else None,
        all(drained_vals) if drained_vals else None,
        sum(remaining_vals) if remaining_vals else None,
    )


def record_stop_metrics(
    *,
    node: str,
    layout: HostLayout,
    drain_outcomes: list[DrainOutcome],
    stopped_at: datetime,
    stop_total_s: float,
    previous_release: str | None,
) -> None:
    """Persist `last-stop.json` and emit a structured stop metrics log line."""
    quiesce_started_at, quiesce_s, quiesce_drained, quiesce_remaining = _summarize_quiesce(
        drain_outcomes
    )
    record = LastStopRecord(
        stopped_at=stopped_at,
        quiesce_started_at=quiesce_started_at,
        quiesce_s=quiesce_s,
        quiesce_drained=quiesce_drained,
        quiesce_remaining_turns=quiesce_remaining,
        stop_total_s=stop_total_s,
        previous_release=previous_release,
    )
    write_last_stop(layout, record)
    _log.info(
        "stop_services complete node=%s metrics=%s",
        node,
        json.dumps(
            {
                "stopped_at": format_utc_iso(record.stopped_at),
                "quiesce_s": record.quiesce_s,
                "quiesce_drained": record.quiesce_drained,
                "quiesce_remaining_turns": record.quiesce_remaining_turns,
                "stop_total_s": record.stop_total_s,
                "previous_release": record.previous_release,
            },
            sort_keys=True,
        ),
    )


def record_start_metrics(
    *,
    node: str,
    layout: HostLayout,
    release_id: str,
    last_stop: LastStopRecord | None,
    wall_started_at: datetime,
    wall_host_ready: datetime,
    wall_services_ready: datetime,
    timings: dict[str, float],
) -> None:
    """Persist `last-start.json`, clear `last-stop.json`, and log start metrics."""
    payload: dict[str, object] = {
        "release_id": release_id,
        "started_at": format_utc_iso(wall_started_at),
        "host_ready_at": format_utc_iso(wall_host_ready),
        "services_ready_at": format_utc_iso(wall_services_ready),
        "timings": timings,
    }
    if last_stop is not None:
        downtime = build_cross_step_downtime(
            last_stop,
            host_ready_at=wall_host_ready,
            services_ready_at=wall_services_ready,
        )
        if downtime:
            payload["downtime"] = downtime
    try:
        write_text_atomic(layout.last_start_path, json.dumps(payload, indent=2) + "\n")
    except OSError:
        _log.warning("Could not write %s", layout.last_start_path, exc_info=True)
    clear_last_stop(layout)
    _log.info(
        "start_services complete node=%s metrics=%s",
        node,
        json.dumps(payload, sort_keys=True),
    )


def record_bridge_activation_metrics(
    layout: HostLayout,
    *,
    release_id: str,
    bridges_s: float,
    total_s: float,
    last_stop: LastStopRecord | None,
    wall_bridges_end: datetime,
) -> None:
    """Merge bridge phase timing and updated downtime into `<release_id>.json`."""
    status_path = layout.deploy_runs_dir / f"{release_id}.json"
    doc = read_deploy_status(status_path) or {}
    raw_timings = doc.get("timings")
    timings: dict[str, object] = dict(raw_timings) if is_object_dict(raw_timings) else {}
    timings["bridges_s"] = bridges_s
    timings["total_s"] = total_s
    updates: dict[str, object] = {"timings": timings}
    raw_downtime = doc.get("downtime")
    if is_object_dict(raw_downtime):
        downtime: dict[str, object] = dict(raw_downtime)
        prev_service = downtime.get("service_downtime_s")
        if not isinstance(prev_service, bool) and isinstance(prev_service, (int, float)):
            downtime["service_downtime_s"] = round(float(prev_service) + bridges_s, 3)
        if last_stop is not None:
            ready = wall_elapsed_seconds(
                last_stop.stopped_at, wall_bridges_end, label="offline_to_services_ready_s"
            )
            if ready is not None:
                downtime["offline_to_services_ready_s"] = ready
        updates["downtime"] = downtime
    merge_deploy_status_fields(status_path, updates)
    _log.info(
        "activate_release bridges complete release_id=%s metrics=%s",
        release_id,
        json.dumps(updates, sort_keys=True),
    )
