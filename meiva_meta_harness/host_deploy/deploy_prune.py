"""Post-activation cleanup of superseded releases and shared pools.

Pruning removes old release worktrees and pooled dependency trees and can take minutes, so it runs
only after the ``active`` status is durable. A failure here never changes the activation outcome.
"""

from __future__ import annotations

import json
import logging
import shutil
from collections.abc import Callable
from pathlib import Path

from base.host.boundary.json_values import is_object_dict

from .contracts import HostLayout, Monotonic
from .fs_ops import elapsed_seconds, prune_releases, read_deploy_status, write_text_atomic
from .shared_pools import prune_shared_pools

_log = logging.getLogger(__name__)


def prune_superseded(keep_releases: int, layout: HostLayout) -> dict[str, list[str]]:
    """Remove superseded releases and unused pool entries."""
    plan = prune_releases(
        layout.releases_dir,
        current_link=layout.current_link,
        previous_link=layout.previous_link,
        keep=keep_releases,
        dry_run=True,
    )
    for removed in plan.removed:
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
    status_path: Path,
    prune: PruneFn = prune_superseded,
    monotonic: Monotonic | None = None,
    total_start: float | None = None,
) -> None:
    """Prune, then record what was removed (and `prune_s` when timed) in the status document."""
    t_prune_start = monotonic() if monotonic is not None else None
    summary: dict[str, list[str]] = {}
    status = "ok"
    try:
        summary = prune(keep_releases, layout)
    except Exception:
        status = "failed"
        _log.warning("Post-activation prune failed for %s", release_id, exc_info=True)
    prune_end = monotonic() if monotonic is not None else None
    try:
        doc = read_deploy_status(status_path) or {}
        doc.update(prune_pending=False, prune={"status": status, "removed": summary})
        if t_prune_start is not None and prune_end is not None:
            raw_timings = doc.get("timings")
            timings: dict[str, object] = dict(raw_timings) if is_object_dict(raw_timings) else {}
            timings["prune_s"] = elapsed_seconds(t_prune_start, prune_end)
            if total_start is not None:
                timings["total_s"] = elapsed_seconds(total_start, prune_end)
            doc["timings"] = timings
        write_text_atomic(status_path, json.dumps(doc, indent=2) + "\n")
    except OSError:
        _log.warning("Could not record prune result for %s", release_id, exc_info=True)
