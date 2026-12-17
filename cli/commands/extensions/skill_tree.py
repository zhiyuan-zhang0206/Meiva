"""Skill load-dir tree helpers: content hash, preserved subtrees and the skill-bearing predicate.

`$MEIVA_HOME/skills/<name>/` is a copy of a source tree under `meiva_builtins/`; these helpers
decide whether a copy and its source differ, ignoring junk (`IGNORED_NAMES`) and subtrees a local
adapter protects with a `.preserved` marker.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

# Junk that must affect neither a package's tree hash nor its synced copy —
# otherwise e.g. a __pycache__ appearing in a source tree would read as a
# content change. Shared by skills converge (which writes `content_hash`) and
# every drift check that recomputes it. `.preserved` is the local-content
# protection marker (see `preserved_subpaths`) — a marker, not content.
IGNORED_NAMES = frozenset({"__pycache__", ".git", ".DS_Store", ".preserved"})

# The marker file a local adapter drops inside a managed package to protect
# itself from converge re-syncs: a subtree under the load dir carrying this
# marker is never deleted or overwritten, even when its parent package is
# re-copied from source (local adapters live inside a repo-managed package
# directory — e.g. a machine-local `<package>/people` adapter — and a
# wholesale re-copy would silently drop them). Marker-based, not a global
# registry: a new adapter is protected by creating the marker alongside it,
# so there is no central list to forget to extend (audit round 2, #11).
PRESERVED_MARKER = ".preserved"


def preserved_subpaths(dest: Path) -> frozenset[tuple[str, ...]]:
    """Subtrees under `dest` carrying a `PRESERVED_MARKER` file, as
    path-part tuples relative to `dest` (what `tree_hash` skip expects).

    A marker at the package root itself is ignored (it would protect the whole
    package, which converge's bootstrap-only + update-contract already do).
    A preserved subtree is invisible to drift detection (it does not freeze
    its parent package) and survives `_copy_tree` replacement."""
    if not dest.is_dir():
        return frozenset()
    found: set[tuple[str, ...]] = set()
    for marker in dest.rglob(PRESERVED_MARKER):
        rel = marker.parent.relative_to(dest)
        if rel != Path():
            found.add(tuple(rel.parts))
    return frozenset(found)


def _tree_files(root: Path, skip_subtrees: frozenset[tuple[str, ...]]) -> list[tuple[str, Path]]:
    """Sorted `(posix relative path, file)` of every counted file under `root`
    — the one filter `tree_hash` and `differing_paths` share."""
    files: list[tuple[str, Path]] = []
    for f in sorted(root.rglob("*")):
        rel = f.relative_to(root)
        if any(part in IGNORED_NAMES for part in rel.parts):
            continue
        if any(rel.parts[: len(sp)] == sp for sp in skip_subtrees):
            continue
        if f.is_file():
            files.append((rel.as_posix(), f))
    return files


def tree_hash(root: Path, *, skip_subtrees: frozenset[tuple[str, ...]] = frozenset()) -> str:
    """Deterministic content hash of every file under `root` (sorted relative
    path + bytes), ignoring `IGNORED_NAMES` and any `skip_subtrees` (path-part
    tuples relative to `root` — the preserved-local-content carve-out).

    This is the value stored in a package's `content_hash` at converge time; a
    later recompute that differs is the "modified locally" signal (a user edited
    the converge-managed copy). Cheap at this scale (a few MB of markdown)."""
    h = hashlib.sha256()
    for rel, f in _tree_files(root, skip_subtrees):
        h.update(rel.encode())
        h.update(b"\0")
        h.update(f.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def differing_paths(
    a: Path, b: Path, *, skip_subtrees: frozenset[tuple[str, ...]] = frozenset()
) -> list[str]:
    """Sorted relative paths whose bytes differ between trees `a` and `b`
    (present in only one counts), under the same filter as `tree_hash`."""
    left = dict(_tree_files(a, skip_subtrees))
    right = dict(_tree_files(b, skip_subtrees))
    return sorted(
        rel
        for rel in left.keys() | right.keys()
        if rel not in left or rel not in right or left[rel].read_bytes() != right[rel].read_bytes()
    )


def contains_skill_md(d: Path) -> bool:
    """True when `d` holds a SKILL.md at any depth: the "skill-bearing tree" predicate that
    decides whether a source dir is worth syncing. The scanner mounts SKILL.md files at any
    depth (namespaced by folder path), so a `skills/` root holding only nested skills counts."""
    return any(d.rglob("SKILL.md"))
