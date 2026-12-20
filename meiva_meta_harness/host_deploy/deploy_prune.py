"""Post-activation cleanup of superseded releases and shared pools.

Pruning removes old release worktrees and pooled dependency trees and can take minutes, so it runs
only after the ``active`` status is durable. A failure here never changes the activation outcome.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from .contracts import HostLayout
from .deploy_timings import StageRecorder, merge_into_status
from .fs_ops import default_run_subprocess, prune_releases
from .git_store import remove_release_worktree
from .shared_pools import prune_shared_pools

_log = logging.getLogger(__name__)


def prune_superseded(keep_releases: int, layout: HostLayout) -> dict[str, list[str]]:
    """Remove releases (worktree and ref), and unused pool entries."""
    plan = prune_releases(
        layout.releases_dir,
        current_link=layout.current_link,
        previous_link=layout.previous_link,
        keep=keep_releases,
        dry_run=True,
    )
    for removed in plan.removed:
        remove_release_worktree(layout.host_home, removed, default_run_subprocess)
        shutil.rmtree(layout.releases_dir / removed)
    survivors = (
        [p for p in sorted(layout.releases_dir.iterdir()) if p.is_dir()]
        if layout.releases_dir.is_dir()
        else []
    )
    return {
        "releases": list(plan.removed),
        "shared_pools": list(prune_shared_pools(layout.host_home, survivors)),
    }


PruneFn = Callable[[int, HostLayout], dict[str, list[str]]]


def run_post_active_prune(
    release_id: str,
    keep_releases: int,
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
            summary = prune(keep_releases, layout)
            meta.update({f"{k}_removed": len(v) for k, v in summary.items()})
    except Exception:
        status = "failed"
        _log.warning("Post-activation prune failed for %s", release_id, exc_info=True)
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
        _log.warning("Could not record prune result for %s", release_id, exc_info=True)
