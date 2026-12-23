# meiva:note
# What this tool is configured with, and the numbers it judges by. Nothing here reads the
# world: a path is a value, a threshold is a number, and the two errors are what the
# readers of another agent's ledger and of the off-limits files can raise. `scripts/host_ops/docs/worktree-gc.meiva.okf.md`
# owns the reasoning behind every constant below.

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, Required, TypedDict


@dataclass(frozen=True)
class Settings:
    # meiva:note
    # Every path is resolved once, before a round starts: one copy of this tool runs against
    # the live home, another against a fixture, and the difference is this value alone.
    repo: Path
    roots: tuple[Path, ...]
    probe: Path | None
    probe_ledger: Path
    hold: Path
    ledger: Path
    never: Path


class TreeRow(TypedDict, total=False):
    # meiva:note
    # One worktree, as the judge saw it. The two producers — the snapshot probe's ledger and this
    # tool's own `git worktree list` — write the same shape; a field a given producer does not
    # supply is simply absent, so every read below is a `.get`.
    path: Required[str]
    branch: NotRequired[str | None]
    head: NotRequired[str]
    size_gib: NotRequired[float | None]
    verdict: NotRequired[str]
    # meiva:note
    # The probe's own PR list, and the two fields the deletion gate resolves for itself when the
    # snapshot carries no verdict to rest on.
    pr: NotRequired[list[dict[str, object]]]
    resolved_pr: NotRequired[int]
    merged_at: NotRequired[str | None]


class SurfaceEntry(TypedDict, total=False):
    # meiva:note
    # One directory under `<root>/.worktrees` that no registration of this root accounts for.
    tree: str
    path: str
    size_gib: float | None
    gitdir: str


class SurfaceReport(TypedDict):
    # meiva:note
    # Both directions of the surface check: registrations without a directory, and directories no
    # registration knows about, split by why they are not ours to touch.
    root: str
    registered: int
    missing_dirs: list[str]
    ghosts: list[SurfaceEntry]
    foreign: list[SurfaceEntry]
    not_a_tree: list[SurfaceEntry]


class StashReport(TypedDict, total=False):
    # meiva:note
    # The repo-scoped stash inventory: reported, never a veto.
    root: str
    count: int | None
    oldest_days: float | None
    debt: bool
    entries: list[dict[str, object]]
    error: str


class OffLimitsUnreadableError(RuntimeError):
    # meiva:note
    # The hold file or the never-list cannot be read. Nothing may catch this and carry on: an
    # unread list looks like an empty one, and the next step deletes a tree.
    pass


class ProbeUnavailableError(RuntimeError):
    # meiva:note
    # The snapshot judge cannot be read: absent, unreadable, stale, or not JSON. A caller that
    # catches this degrades to the moment-of-deletion gate; it never reads as "nothing to do".
    pass


# meiva:note
# The disk gate. Two independent readings of the same fact, either one opens it: fewer than
# AVAIL_TRIGGER_GIB free, or the volume at or above USED_PCT_TRIGGER. Above both, a run
# reclaims nothing and says so (no churn, no surprises).
AVAIL_TRIGGER_GIB = 30.0
USED_PCT_TRIGGER = 85.0
MAX_PER_RUN = 5

# meiva:note
# Two cool-offs on the clocks that actually move, because "the tree is older than an hour" is
# neither of them. A tree was once reclaimed minutes after its PR
# merged, while the result was still being read; its last commit was hours old, so every age
# guard passed. The merge happens in the shared checkout (`gh pr merge`), so the tree's own
# last commit never moves when it matters most — only `mergedAt` sees that clock.
#
# The owner is still watching a PR this young, whatever the tree's own commit age says.
MERGE_COOLOFF_MIN = 30
# meiva:note
# ONE hour, not half: this mirrors the probe's freshness guard, so a round that runs without
# the snapshot judge (the probe is blind, or the root is not its repo) is never looser than a
# round that has it.
COMMIT_COOLOFF_MIN = 60

# meiva:note
# A probe ledger line older than this is a judge that stopped looking — the same 15 minutes the
# probe itself allows between rounds.
PROBE_MAX_AGE_S = 900.0
