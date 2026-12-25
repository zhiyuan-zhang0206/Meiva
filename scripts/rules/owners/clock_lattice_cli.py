# meiva:note
# The command-line entry of the clock-lattice rule: it reads the roles this repository declares, the
# policy, the family modules' text and the checkout's file set once, and hands those values to
# `scripts/rules/owners/clock_lattice.py`, which opens nothing. A stale local hook or script that starts
# this rule's module instead reads a refusal naming this shell, never an empty pass.

from __future__ import annotations

import re
import sys
from collections.abc import Iterable
from pathlib import Path

# meiva:link scripts/docs/scripts.md
_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts.rules.meizel_adapter import (  # noqa: E402
    SourceTree,
    admission,
    changed_scope,
    load_policy_allowances,
    python_files,
    read_utf8_text,
    resolve_targets,
    roles_at,
    scan_roots,
    select_packages,
    source_tree,
    split_only,
)
from scripts.rules.owners import clock_lattice  # noqa: E402


# meiva:note
# The directories the rule scans by default: the production and tooling roles of the checkout's own
# roles table, read for the root the caller names.
def scan_dirs_of(root: Path) -> tuple[str, ...]:
    return select_packages(roles_at(root), "application", "standalone", "tooling")


__all__ = ["lattice_of", "main", "scan_dirs_of", "scan_file", "stale_entries"]

# meiva:note
# pytest owns a test file's path insertion, so a test file is never a lattice site.
_TEST_PATTERNS = (
    re.compile(r"(^|/)tests?/"),
    re.compile(r"(^|/)test_[^/]+\.py$"),
    re.compile(r"_test\.py$"),
)


# meiva:note
# The lattice a checkout declares: the policy's two tables, and the `CLOCKS` tables of the family
# modules it names, read here because the rule may not read.
def lattice_of(root: Path) -> clock_lattice.Lattice:
    policy = load_policy_allowances(root)
    family = tuple(policy.names("clock-lattice", "family-modules"))
    return clock_lattice.Lattice.of(policy, _texts(source_tree(root), family))


def _texts(tree: SourceTree, relatives: Iterable[str]) -> dict[str, str]:
    return {
        rel: text
        for rel in relatives
        if (text := read_utf8_text(tree, tree.root / rel)) is not None
    }


def _rel_path(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


# meiva:note
# One file judged from what is on disk: the name the rule reports, its text, and the lattice.
def scan_file(path: Path, *, repo_root: Path, lattice: clock_lattice.Lattice) -> list[str]:
    source = read_utf8_text(source_tree(repo_root), path)
    if source is None:
        return []
    return clock_lattice.scan_source(_rel_path(path, repo_root), source, lattice=lattice)


def _scan(
    paths: list[Path], scope: frozenset[str] | None, *, root: Path, lattice: clock_lattice.Lattice
) -> list[str]:
    tree = source_tree(root)
    errors: list[str] = []
    for path in paths:
        for p in python_files(tree, [path]):
            rel = _rel_path(p, root)
            if any(pattern.search(rel) for pattern in _TEST_PATTERNS):
                continue
            if scope is not None and rel not in scope:
                continue
            errors.extend(scan_file(p, repo_root=root, lattice=lattice))
    return errors


# meiva:note
# The stale-allowlist pass: the family modules and every exempted file must still exist, and an
# exemption must still name something the file binds. Only the files the lattice names are asked
# about, so a scan of a tree that is not a checkout still answers.
def stale_entries(root: Path, lattice: clock_lattice.Lattice) -> list[str]:
    wanted = {*lattice.family_modules, *(rel for rel, _ in lattice.independent)}
    tree = source_tree(root)
    existing = {rel for rel in wanted if tree.is_file(root / rel)}
    return clock_lattice.stale_allowlist_entries(existing, _texts(tree, existing), lattice=lattice)


@admission.scoped
def main(
    argv: list[str],
    *,
    scan_dirs: tuple[str, ...],
    repo_root: Path,
    lattice: clock_lattice.Lattice | None = None,
) -> int:
    root = repo_root
    tree = source_tree(root)
    lattice = lattice_of(root) if lattice is None else lattice
    argv, only = split_only(argv)
    if argv:
        resolved, missing = resolve_targets(tree, argv)
        if missing:
            print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
            return 1
        paths = [root / entry for entry in resolved if entry.endswith(".py")]
    else:
        paths = scan_roots(tree, scan_dirs)
    # meiva:note
    # `--only` (the commit hook) judges the changed files under the default scope; the lattice's own
    # family modules are inputs: editing one re-judges every file.
    scope = changed_scope(tree, only, inputs=lattice.family_modules)
    errors = _scan(paths, scope, root=root, lattice=lattice)
    if not argv:
        errors.extend(stale_entries(root, lattice))
    for err in errors:
        print(err, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    root = Path.cwd()
    raise SystemExit(main(sys.argv[1:], scan_dirs=scan_dirs_of(root), repo_root=root))
