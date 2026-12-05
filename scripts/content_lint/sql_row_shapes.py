from __future__ import annotations

import ast
import re
from collections import Counter
from collections.abc import Iterator
from hashlib import sha256
from pathlib import Path

from pglast.parser import ParseError, parse_sql_json
from pydantic import JsonValue, TypeAdapter

from base.deploy.schema.migration_layout import git_probe

_TREE = TypeAdapter(dict[str, JsonValue])
_BASELINE = Path("scripts/content_lint/sql_row_shape_baseline.txt")
_SQL = re.compile(r"\b(?:select|insert)\b", re.IGNORECASE)
_BIND = re.compile(r"%(?:\([a-zA-Z_][a-zA-Z_0-9]*\))?[sbt]")
_FORMAT_SLOT = re.compile(r"\{(?:[a-zA-Z_][a-zA-Z_0-9]*|[0-9]+)?\}")


def _sql_strings(tree: ast.AST) -> Iterator[tuple[str, int]]:
    if isinstance(tree, ast.JoinedStr):
        text = "".join(
            node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else "slot"
            for node in tree.values
        )
        yield text, tree.lineno
    elif isinstance(tree, ast.Constant) and isinstance(tree.value, str):
        yield tree.value, tree.lineno
    else:
        for child in ast.iter_child_nodes(tree):
            yield from _sql_strings(child)


def _star_projection(value: JsonValue) -> bool:
    if not isinstance(value, dict):
        return False
    target = value.get("ResTarget")
    expr = target.get("val") if isinstance(target, dict) else None
    if not isinstance(expr, dict):
        return False
    for kind, children in (("ColumnRef", "fields"), ("A_Indirection", "indirection")):
        projection = expr.get(kind)
        fields = projection.get(children) if isinstance(projection, dict) else None
        if isinstance(fields, list) and any(
            isinstance(field, dict) and "A_Star" in field for field in fields
        ):
            return True
    return False


def _issues(value: JsonValue) -> Iterator[str]:
    if isinstance(value, list):
        for item in value:
            yield from _issues(item)
    if not isinstance(value, dict):
        return
    for kind, node in value.items():
        if (
            kind == "InsertStmt"
            and isinstance(node, dict)
            and not node.get("cols")
            and node.get("selectStmt")
        ):
            yield "positional-insert"
        if (
            kind == "targetList"
            and isinstance(node, list)
            and any(_star_projection(item) for item in node)
        ):
            yield "select-star"
        yield from _issues(node)


def shape_issues(query: str) -> tuple[str, ...]:
    if not _SQL.search(query):
        return ()
    sql = _BIND.sub("$1", _FORMAT_SLOT.sub("slot", query))
    try:
        tree = parse_sql_json(sql)
    except ParseError:
        if "?" not in sql:
            return ()
        try:
            tree = parse_sql_json(sql.replace("?", "$1"))
        except ParseError:
            return ()
    return tuple(_issues(_TREE.validate_json(tree)))


def _source_sql(path: Path) -> Iterator[tuple[str, int]]:
    text = path.read_text()
    if path.suffix == ".sql":
        yield text, 1
    elif _SQL.search(text):
        yield from _sql_strings(ast.parse(text))


def _baseline(text: str) -> Counter[str]:
    return Counter(line for line in text.splitlines() if line and not line.startswith("#"))


def _baseline_changes(repo: Path, base: str | None, current: Counter[str]) -> list[str]:
    if base is None:
        return []
    tree = git_probe(["ls-tree", base, "--", str(_BASELINE)], cwd=repo)
    if tree.returncode:
        return ["SQL row shapes: cannot locate the baseline in the base revision"]
    if not tree.stdout:
        return []
    old = git_probe(["show", f"{base}:{_BASELINE}"], cwd=repo)
    if old.returncode:
        return ["SQL row shapes: cannot read the baseline in the base revision"]
    return [f"SQL row-shape baseline grew: {key}" for key in current - _baseline(old.stdout)]


def check_sql_row_shapes(repo: Path, base: str | None) -> list[str]:
    listing = git_probe(["ls-files", "-z", "--", "*.py", "*.sql"], cwd=repo)
    if listing.returncode:
        return ["SQL row shapes: cannot enumerate the repository SQL sources"]
    baseline_path = repo / _BASELINE
    baseline = _baseline(baseline_path.read_text())
    findings = _baseline_changes(repo, base, baseline)
    for name in listing.stdout.split("\0"):
        if not name:
            continue
        rel = Path(name)
        path = repo / rel
        if "tests" in rel.parts or rel.name.startswith("test_") or not path.is_file():
            continue
        for query, line in _source_sql(path):
            for rule in shape_issues(query):
                digest = sha256(query.strip().encode()).hexdigest()[:16]
                key = f"{rule} {name} {digest}"
                if baseline[key]:
                    baseline[key] -= 1
                else:
                    findings.append(f"{name}:{line}: {rule}: list the columns explicitly [{key}]")
    return findings
