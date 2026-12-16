"""Post-activation cleanup of superseded releases and backups.

Pruning removes old virtualenvs and ``node_modules`` trees and can take minutes, so it runs only
after the ``active`` status is durable. A failure here never changes the deployment outcome.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path

from .contracts import ActivateSpec, HostLayout
from .deploy_timings import StageRecorder, merge_into_status
from .fs_ops import prune_backups, prune_releases

_log = logging.getLogger(__name__)


def prune_superseded(spec: ActivateSpec, layout: HostLayout) -> dict[str, list[str]]:
    """Remove releases and backups beyond ``keep_releases``; returns what was removed."""
    removed: dict[str, list[str]] = {}
    if "backend" in spec.components:
        removed["backend_releases"] = list(
            prune_releases(
                layout.releases_dir,
                current_link=layout.current_link,
                previous_link=layout.previous_link,
                keep=spec.keep_releases,
            ).removed
        )
        removed["backups"] = list(
            prune_backups(
                layout.backups_dir,
                keep=spec.keep_releases,
                protected_names={spec.release_id},
            )
        )
    if "web" in spec.components and spec.web_label is not None:
        removed["web_releases"] = list(
            prune_releases(
                layout.web_releases_dir,
                current_link=layout.web_current_link,
                previous_link=layout.web_previous_link,
                keep=spec.keep_releases,
            ).removed
        )
    return removed


PruneFn = Callable[[ActivateSpec, HostLayout], dict[str, list[str]]]


def run_post_active_prune(
    spec: ActivateSpec,
    layout: HostLayout,
    *,
    recorder: StageRecorder,
    status_path: Path,
    prune: PruneFn = prune_superseded,
) -> None:
    """Prune, then record ``prune_s`` and what was removed in the status document and events."""
    summary: dict[str, list[str]] = {}
    status = "ok"
    try:
        with recorder.stage("prune") as meta:
            summary = prune(spec, layout)
            meta.update({f"{k}_removed": len(v) for k, v in summary.items()})
    except Exception:
        status = "failed"
        _log.warning("Post-activation prune failed for %s", spec.release_id, exc_info=True)
    stages = [s for s in recorder.stages() if s["name"] == "prune"]
    duration = stages[-1]["duration_s"] if stages else None
    try:
        merge_into_status(
            status_path,
            recorder.stages(),
            extra={
                "prune_pending": False,
                "prune": {"status": status, "prune_s": duration, "removed": summary},
            },
        )
    except OSError:
        _log.warning("Could not record prune result for %s", spec.release_id, exc_info=True)
