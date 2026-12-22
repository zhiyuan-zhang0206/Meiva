"""Locality rules for the structure gate: single decision owners, and the shared site reporting.

The rules measure `path::target -> [line, ...]` sites per module. Single decision owners (Rule 5),
path imports (Rule 6) and ambient state (Rule 9) are documented in scripts/lint/code_structure.py.
Reaching another package's private names is no longer measured here: meizel reports it as
`private-name` and `private-module`.
"""

from __future__ import annotations

import ast
import re

from scripts.rules.language import path_imports
from scripts.rules.owners import decisions
from scripts.rules.state import ambient_state

SECTIONS = ("owner_bypasses",)
# White-box tests reach into privates by design; only test *directories* are
# exempt, since a governed module may legitimately be named test_*.py.
_TEST_DIR = re.compile(r"(^|/)tests?/")
Sites = dict[str, list[int]]


def measure(
    tree: ast.Module, rel_path: str, roots: tuple[str, ...], table: decisions.Table
) -> dict[str, Sites]:
    if _TEST_DIR.search(rel_path):
        return {kind: {} for kind in SECTIONS}
    return {"owner_bypasses": decisions.owner_bypasses(tree, rel_path, roots, table)}


def _site_message(kind: str, target: str, table: decisions.Table) -> str:
    if kind == path_imports.SECTION:
        return path_imports.site_message(target)
    if kind == ambient_state.SECTION:
        return ambient_state.site_message(target) or ""
    return decisions.site_message(target, table)


def site_errors(measured: dict[str, Sites], table: decisions.Table) -> list[str]:
    """One error per measured locality, path-import and ambient-state site."""
    errors: list[str] = []
    for kind, sites in measured.items():
        for key, lines in sorted(sites.items()):
            path, _, target = key.partition("::")
            detail = _site_message(kind, target, table)
            errors.extend(f"{path}:{line}: {detail}" for line in sorted(lines))
    return errors
