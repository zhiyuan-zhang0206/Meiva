"""Inspect the deployment record written by the target Host."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from meiva_meta_harness.deploy_tools.contracts import HostLayout
from meiva_meta_harness.host_deploy import read_deploy_status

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
    if doc is None:
        return None
    raw = doc.get("stages")
    stages = [stage for stage in raw if is_object_dict(stage)] if is_object_list(raw) else []
    header = f"Release {release_id}  status={doc.get('status')}  updated_at={doc.get('updated_at')}"
    summary = "".join(f"\n  {key}: {doc[key]}" for key in _SUMMARY_KEYS if key in doc)
    return render_stage_table(stages, title=header) + summary + _prune_line(doc), doc
