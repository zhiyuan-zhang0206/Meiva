"""Plain-text timing tables for fleet updates and recorded deploy runs."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from services.agent_runner.host_deploy import read_deploy_status

from .contracts import HostLayout
from .fleet_config import FleetRolloutResult, HostRolloutResult

_EXPORTED_KEYS = frozenset(
    {
        "status",
        "timings",
        "prune",
        "bundle_kind",
        "cache_hits",
        "changed_paths_count",
        "restarted_services",
        "skipped_services",
        "host_downtime_external_s",
        "host_downtime_internal_s",
        "quiesced",
    }
)
_SUMMARY_KEYS = (
    "bundle_kind",
    "cache_hits",
    "restarted_services",
    "skipped_services",
    "host_downtime_external_s",
    "host_downtime_internal_s",
)


def _meta_label(stage: Mapping[str, object]) -> str:
    meta = stage.get("meta")
    if not is_object_dict(meta):
        return ""
    return " ".join(f"{key}={value}" for key, value in meta.items())


def _seconds(stage: Mapping[str, object]) -> float:
    duration = stage.get("duration_s")
    return float(duration) if isinstance(duration, int | float) else 0.0


def render_stage_table(stages: Sequence[Mapping[str, object]], *, title: str) -> str:
    """One row per stage in start order; ``*`` marks the slowest stage of the table."""
    ordered = sorted(stages, key=lambda s: str(s.get("started_at", "")))
    if not ordered:
        return f"{title}\n  (no stage timings recorded)"
    slowest = max(_seconds(s) for s in ordered)
    rows = [("", "LEG", "STAGE", "SECONDS", "STATUS", "DETAIL")]
    for stage in ordered:
        rows.append(
            (
                "*" if _seconds(stage) == slowest and slowest > 0 else "",
                str(stage.get("leg", "")),
                str(stage.get("name", "")),
                f"{_seconds(stage):.3f}",
                str(stage.get("status", "")),
                _meta_label(stage),
            )
        )
    widths = [max(len(row[i]) for row in rows) for i in range(5)]
    lines = [title]
    for row in rows:
        cells = [row[i].rjust(widths[i]) if i == 3 else row[i].ljust(widths[i]) for i in range(5)]
        lines.append(("  " + "  ".join(cells) + "  " + row[5]).rstrip())
    return "\n".join(lines)


def render_fleet_timings(result: FleetRolloutResult) -> str:
    """Timing summary for a finished fleet rollout: controller totals, then one table per host."""
    blocks: list[str] = [] if result.ok else [result.message]
    if result.controller_timings:
        summary = ", ".join(f"{k}={v:g}" for k, v in sorted(result.controller_timings.items()))
        blocks.append(f"Controller {result.release_id}: {summary}")
    for host in result.hosts:
        verdict = host.outcome or ("ok" if host.ok else "FAILED")
        phases = " ".join(f"{name}={seconds:g}s" for name, seconds in host.phase_s.items())
        title = f"Host {host.name} ({verdict}{', ' + phases if phases else ''})"
        table = render_stage_table(host.stages, title=title)
        blocks.append(table + "\n" + _host_summary(host))
        if not result.ok:
            blocks.append(_host_state(host))
    return "\n\n".join(blocks)


def _host_state(host: HostRolloutResult) -> str:
    """Where a host stands after an incomplete update; the operator repairs it by hand."""
    failed = f" failed_service={host.failed_service}" if host.failed_service else ""
    return (
        f"  {host.name}: {host.outcome or 'unknown'}: {host.message}\n"
        f"  {host.name}: current={host.current_target or 'unknown'}"
        f" previous={host.previous_target or 'unknown'}"
        f" restarted={','.join(host.restarted_services) or '-'}{failed}"
        f" quiesced={'true' if host.quiesced else 'false'}"
    )


def _fmt_s(value: float | None) -> str:
    return "n/a" if value is None else f"{value:g}s"


def _host_summary(host: HostRolloutResult) -> str:
    return (
        f"  bundle={host.bundle_kind or 'n/a'}"
        f" cache_hits={','.join(host.cache_hits) or '-'}"
        f" restarted={','.join(host.restarted_services) or '-'}"
        f" skipped={','.join(host.skipped_services) or '-'}\n"
        f"  host_downtime: external={_fmt_s(host.host_downtime_external_s)}"
        f" internal={_fmt_s(host.host_downtime_internal_s)}"
    )


def _read_json_object(path: Path) -> dict[str, object] | None:
    if not path.is_file():
        return None
    try:
        parsed = object_of(json.loads, path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return parsed if is_object_dict(parsed) else None


def _collect_stages(*docs: Mapping[str, object] | None) -> list[dict[str, object]]:
    stages: list[dict[str, object]] = []
    for doc in docs:
        raw = None if doc is None else doc.get("stages")
        if is_object_list(raw):
            stages.extend(s for s in raw if is_object_dict(s))
    return stages


def _prune_line(doc: Mapping[str, object] | None) -> str:
    if doc is None:
        return ""
    prune = doc.get("prune")
    if is_object_dict(prune):
        return f"\n  prune: status={prune.get('status')} prune_s={prune.get('prune_s')}"
    return "\n  prune: pending" if doc.get("prune_pending") is True else ""


def inspect_release(home: Path, release_id: str) -> tuple[str, dict[str, object]] | None:
    """Rendered table and JSON document for the run recorded under ``home``; ``None`` if absent."""
    runs_dir = HostLayout(home.resolve()).deploy_runs_dir
    doc = read_deploy_status(runs_dir / f"{release_id}.json")
    controller_doc = _read_json_object(runs_dir / f"{release_id}.controller.json")
    if doc is None and controller_doc is None:
        return None
    stages = _collect_stages(doc, controller_doc)
    header = f"Release {release_id}"
    if doc is not None:
        header += f"  status={doc.get('status')}  updated_at={doc.get('updated_at')}"
    merged: dict[str, object] = {"release_id": release_id, "stages": stages}
    merged.update({k: v for k, v in (doc or {}).items() if k in _EXPORTED_KEYS})
    summary = "".join(f"\n  {k}: {doc[k]}" for k in _SUMMARY_KEYS if doc is not None and k in doc)
    return render_stage_table(stages, title=header) + summary + _prune_line(doc), merged
