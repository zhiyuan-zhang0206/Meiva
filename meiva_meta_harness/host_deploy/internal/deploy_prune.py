"""Online staging cleanup of superseded host, shared-pool, harness, and staging artifacts.

Pruning removes old release worktrees, pooled dependency trees, old harness releases, and leftover
staging entries during the online ``stage`` phase (after building, before returning), so
activation never blocks on recursive directory removal. Failures are logged and recorded without
failing ``stage``.
"""

from __future__ import annotations

import logging
import shutil
from collections.abc import Callable, Collection
from pathlib import Path

from base.native_process.loaded_commit import RELEASE_RECORD, read_release_record
from base.paths import harness_root

from ..contracts import HostLayout
from ..fs_ops import prune_releases, read_symlink_target, select_releases_to_prune
from .shared_pools import prune_shared_pools

_log = logging.getLogger(__name__)


def prune_superseded(
    keep_releases: int,
    layout: HostLayout,
    *,
    protected_releases: Collection[str] = (),
) -> dict[str, list[str]]:
    """Remove superseded host releases and unused shared pool entries."""
    plan = prune_releases(
        layout.releases_dir,
        current_link=layout.current_link,
        previous_link=layout.previous_link,
        keep=keep_releases,
        dry_run=True,
        extra_protected=protected_releases,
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


def _protected_harness_shas(
    harness_dir: Path,
    harness_releases: Path,
    layout: HostLayout,
    *,
    extra_protected: Collection[str],
) -> set[str] | None:
    protected = set(extra_protected)
    resolved_releases = harness_releases.resolve()
    current_target = read_symlink_target(harness_dir / "current")
    if current_target is not None and current_target.parent == resolved_releases:
        protected.add(current_target.name)
    for link in (layout.current_link, layout.previous_link):
        target = read_symlink_target(link)
        if target is None or not target.is_dir():
            continue
        record = read_release_record(target)
        if record is None:
            _log.warning(
                "Could not read %s for %s; skipping harness prune to protect its harness",
                RELEASE_RECORD,
                target,
            )
            return None
        protected.add(record.commit)
    return protected


def prune_harness_releases(
    meiva_home: Path,
    *,
    layout: HostLayout,
    keep_releases: int,
    protected_shas: Collection[str] = (),
) -> list[str]:
    """Remove superseded `<meiva_home>/harness/releases/<sha>` directories."""
    harness_dir = harness_root(meiva_home)
    releases_dir = harness_dir / "releases"
    if not releases_dir.is_dir():
        return []
    protected = _protected_harness_shas(
        harness_dir,
        releases_dir,
        layout,
        extra_protected=protected_shas,
    )
    if protected is None:
        return []
    entries = [
        (child.name, child.lstat().st_mtime_ns)
        for child in sorted(releases_dir.iterdir())
        if not child.name.startswith(".") and (child.is_dir() or child.is_symlink())
    ]
    _kept, removed = select_releases_to_prune(
        entries, protected_names=protected, keep=keep_releases
    )
    for name in removed:
        candidate = releases_dir / name
        if candidate.is_symlink():
            candidate.unlink()
        else:
            shutil.rmtree(candidate)
    return list(removed)


def prune_stale_staging(layout: HostLayout, *, keep: Collection[str] = ()) -> list[str]:
    """Remove leftover `root-stage-*` and `upload-*` staging entries not in `keep`."""
    staging_dir = layout.deploy_staging_dir
    if not staging_dir.is_dir():
        return []
    keep_set = set(keep)
    removed: list[str] = []
    for child in sorted(staging_dir.iterdir()):
        if child.name in keep_set or not child.name.startswith(("root-stage-", "upload-")):
            continue
        if child.is_dir() and not child.is_symlink():
            shutil.rmtree(child)
        else:
            child.unlink()
        removed.append(child.name)
    return removed


PruneFn = Callable[[int, HostLayout], dict[str, list[str]]]
