# meiva:link scripts/lint/docs/lint.md

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent

sys.path.insert(0, str(_REPO_ROOT))

# meiva:link scripts/docs/scripts.md
from meiva_meta_harness.host.env.boot_actions import enter_scratch_home  # noqa: E402

if __name__ == "__main__":
    enter_scratch_home()

from meizel.api import (  # noqa: E402
    lint_common,
    roles_at,
    select_packages,
    source_tree,
)

ROLES = roles_at(_REPO_ROOT)

SCAN_DIRS = select_packages(ROLES, "application", "standalone", "tooling")

_TEST_PATTERNS = (
    re.compile(r"(^|/)tests?/"),
    re.compile(r"(^|/)test_[^/]+\.py$"),
    re.compile(r"_test\.py$"),
)
_UPDATE_SET_PATTERN = re.compile(
    r"\bUPDATE\s+(?:public\.)?agents_meta\b[^;]*?\bSET\b"
    r"(?P<set>.*?)(?:\bWHERE\b|\bRETURNING\b|;|$)",
    re.IGNORECASE | re.DOTALL,
)
_SET_STATUS = re.compile(r"(?:^|,)\s*status\s*=\s*('terminated'|%s)", re.IGNORECASE)
_INSERT_VALUES = re.compile(
    r"\bINSERT\s+INTO\s+(?:public\.)?agents_meta\s*\(([^)]+)\)\s*"
    r"VALUES\s*((?:\([^()]+\)\s*,?\s*)+)",
    re.IGNORECASE,
)
_VALUE_GROUP = re.compile(r"\(([^()]+)\)")
_TERMINATED_WRITE = "agents_meta writes the retired status 'terminated'"


def _sql_literal(node: ast.expr) -> str | None:
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _sql_literal(node.left), _sql_literal(node.right)
        return None if left is None or right is None else left + right
    return None


def _param_sources(node: ast.expr | None) -> list[ast.expr] | None:
    if node is None or not isinstance(node, ast.Tuple | ast.List):
        return None
    return list(node.elts)


def _is_execute_call(node: ast.Call) -> bool:
    return isinstance(node.func, ast.Attribute) and node.func.attr == "execute"


def _is_terminated(value: ast.expr) -> bool:
    if isinstance(value, ast.Constant):
        return value.value == "terminated"
    return isinstance(value, ast.Attribute) and (
        value.attr == "TERMINATED" or (value.attr == "value" and _is_terminated(value.value))
    )


def _terminated_value(sql: str, value: str, offset: int, params: list[ast.expr] | None) -> bool:
    if value.lower() == "'terminated'":
        return True
    if value != "%s" or params is None:
        return False
    index = sql.count("%s", 0, offset)
    return index < len(params) and _is_terminated(params[index])


def _writes_terminated(sql: str, params: list[ast.expr] | None) -> bool:
    for update in _UPDATE_SET_PATTERN.finditer(sql):
        if any(
            _terminated_value(sql, match[1], update.start("set") + match.start(1), params)
            for match in _SET_STATUS.finditer(update["set"])
        ):
            return True
    for insert in _INSERT_VALUES.finditer(sql):
        columns = [column.strip().lower() for column in insert[1].split(",")]
        if "status" not in columns:
            continue
        index = columns.index("status")
        for row in _VALUE_GROUP.finditer(insert[2]):
            values = row[1].split(",")
            if index >= len(values):
                continue
            offset = (
                insert.start(2) + row.start(1) + sum(len(value) + 1 for value in values[:index])
            )
            if _terminated_value(sql, values[index].strip(), offset, params):
                return True
    return False


def violations_in_source(src: str) -> list[tuple[int, str]]:
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    violations: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_execute_call(node):
            continue
        if not node.args:
            continue
        sql = _sql_literal(node.args[0])
        if sql is None or "agents_meta" not in sql.lower():
            continue
        params = _param_sources(node.args[1]) if len(node.args) > 1 else None
        if _writes_terminated(sql, params):
            violations.append((node.lineno, _TERMINATED_WRITE))
    return violations


def _scan_file(path: Path) -> list[tuple[int, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    return violations_in_source(text)


def _is_test_file(rel_path: str) -> bool:
    return any(p.search(rel_path) for p in _TEST_PATTERNS)


def _iter_py_files(roots: list[Path], repo_root: Path) -> list[Path]:
    return lint_common.python_files(source_tree(repo_root), roots)


def main(
    argv: list[str],
    *,
    repo_root: Path = _REPO_ROOT,
) -> int:
    argv, only = lint_common.split_only(argv)
    if argv:
        missing = [arg for arg in argv if not Path(arg).exists()]
        if missing:
            print(f"error: target path(s) not found: {', '.join(missing)}", file=sys.stderr)
            return 1
    tree = source_tree(repo_root)
    targets = [Path(a).resolve() for a in argv] if argv else lint_common.scan_roots(tree, SCAN_DIRS)
    scope = lint_common.changed_scope(tree, only, inputs=("scripts/lint/no_terminated_writes.py",))

    total = 0
    for path in sorted(lint_common.restrict(_iter_py_files(targets, repo_root), scope, repo_root)):
        rel = (
            path.relative_to(repo_root).as_posix()
            if path.is_relative_to(repo_root)
            else path.as_posix()
        )
        if _is_test_file(rel):
            continue
        for lineno, reason in _scan_file(path):
            total += 1
            print(f"{rel}:{lineno}: {reason}.")

    if total:
        print(
            f"\n{total} violation(s). See scripts/lint/docs/lint.md.",
            file=sys.stderr,
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
