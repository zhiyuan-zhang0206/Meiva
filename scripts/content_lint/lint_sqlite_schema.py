#!/usr/bin/env python3
"""Keep SQLite DDL in schema modules and version access in the shared primitive."""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO_ROOT))

from scripts.rules.contracts import is_test_path  # noqa: E402
from scripts.rules.meizel_adapter import (  # noqa: E402
    changed_scope,
    read_utf8_text,
    resolve_targets,
    source_tree,
    split_only,
    tracked_files,
)

_HOST_SCHEMAS = "meiva_meta_harness/storage/schemas/"
_HARNESS_SCHEMA = "meiva_harness/storage/schema.py"
_PRIMITIVE = "base/db/sqlite/schema.py"
_SQL_GAP = r"(?:\s|--[^\n]*\n|/\*[\s\S]*?\*/)"
_DDL = re.compile(
    rf"(?:^|;){_SQL_GAP}*(?:"
    rf"CREATE{_SQL_GAP}+(?:(?:TEMP(?:ORARY)?|UNIQUE|VIRTUAL){_SQL_GAP}+)?|"
    rf"(?:ALTER|DROP){_SQL_GAP}+)"
    r"(?:TABLE|INDEX|VIEW|TRIGGER)\b",
    re.IGNORECASE,
)
_VERSION_PRAGMA = re.compile(
    rf"(?:^|;){_SQL_GAP}*PRAGMA{_SQL_GAP}+"
    rf"(?:[\w\x22\x27\x60\[\]]+{_SQL_GAP}*\.{_SQL_GAP}*)?"
    r"(?:\x22|\x27|\x60|\[)?user_version\b",
    re.IGNORECASE,
)


def _violations(source: str, path: str) -> list[tuple[int, str]]:
    violations: list[tuple[int, str]] = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if not isinstance(node, ast.Constant) or not isinstance(node.value, str):
            continue
        schema_owner = path.startswith(_HOST_SCHEMAS) or path == _HARNESS_SCHEMA
        if not schema_owner and _DDL.search(node.value):
            violations.append(
                (node.lineno, f"SQLite DDL belongs in {_HOST_SCHEMAS} or {_HARNESS_SCHEMA}")
            )
        if path != _PRIMITIVE and _VERSION_PRAGMA.search(node.value):
            violations.append((node.lineno, f"SQLite user_version access belongs in {_PRIMITIVE}"))
    return sorted(violations)


def main(argv: list[str], *, repo_root: Path = _REPO_ROOT) -> int:
    """Check production Python for SQL schema and version statements."""
    tree = source_tree(repo_root)
    argv, only = split_only(argv)
    scope = changed_scope(tree, only)
    if argv:
        paths, missing = resolve_targets(tree, argv)
        if missing:
            print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
            return 1
    else:
        paths = sorted(scope) if scope is not None else tracked_files(repo_root)

    failed = False
    for path in paths:
        name = Path(path).name
        if not path.endswith(".py") or is_test_path(path):
            continue
        if name == "conftest.py" or name.startswith("test_") or name.endswith("_test.py"):
            continue
        source = read_utf8_text(tree, repo_root / path)
        if source is None:
            continue
        for lineno, message in _violations(source, path):
            print(f"{path}:{lineno}: {message}")
            failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
