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

from .contracts import HostLayout
from .fs_ops import prune_releases, read_deploy_status, write_text_atomic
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
) -> None:
    """Prune, then record what was removed in the status document."""
    summary: dict[str, list[str]] = {}
    status = "ok"
    try:
        summary = prune(keep_releases, layout)
    except Exception:
        status = "failed"
        _log.warning("Post-activation prune failed for %s", release_id, exc_info=True)
    try:
        doc = read_deploy_status(status_path) or {}
        doc.update(prune_pending=False, prune={"status": status, "removed": summary})
        write_text_atomic(status_path, json.dumps(doc, indent=2) + "\n")
    except OSError:
        _log.warning("Could not record prune result for %s", release_id, exc_info=True)
