from __future__ import annotations

import ast
import re
from hashlib import sha256
from pathlib import Path

from pglast.parser import ParseError, parse_sql_json
from pydantic import JsonValue, TypeAdapter

from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS
from base.deploy.schema.migration_history import RESET_ANCHOR, RESET_INVENTORY
from base.deploy.schema.migration_layout import git_probe, migration_stem
from base.deploy.schema.rollback_proofs import ROLLBACK_PROOFS

type Node = dict[str, JsonValue]

_TREE = TypeAdapter(dict[str, JsonValue])
_IDENTITIES = TypeAdapter(dict[str, str])
_MANIFEST = "base/deploy/schema/rollback_proofs.py"
_TYPES = {
    "bool",
    "bytea",
    "date",
    "float4",
    "float8",
    "int2",
    "int4",
    "int8",
    "jsonb",
    "numeric",
    "text",
    "timestamp",
    "timestamptz",
    "uuid",
    "varchar",
}
_SEED = re.compile(
    r"\bINSERT\s+INTO\s+schema_migrations\s*\(\s*name\s*,\s*rollback_safe\s*\)"
    r"\s*VALUES\s*\(\s*'([^']+)'\s*,\s*true\s*\)",
    re.IGNORECASE,
)


def _node(value: JsonValue = None) -> Node:
    return value if isinstance(value, dict) else {}


def _items(value: JsonValue = None) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _strings(value: JsonValue = None) -> tuple[JsonValue, ...]:
    return tuple(_node(_node(item).get("String")).get("sval") for item in _items(value))


def _column_type(value: JsonValue) -> bool:
    node = _node(value)
    names = _strings(node.get("names"))
    return (
        node.keys() <= {"names", "typemod", "location"}
        and bool(names)
        and isinstance(names[-1], str)
        and names[-1] in _TYPES
        and names[:-1] in ((), ("pg_catalog",))
    )


def _constraint(value: JsonValue) -> bool:
    node = _node(_node(value).get("Constraint"))
    return node.keys() <= {"contype", "keys", "location"} and node.get("contype") in (
        "CONSTR_NOTNULL",
        "CONSTR_NULL",
        "CONSTR_PRIMARY",
    )


def _column(value: JsonValue, *, new_table: bool) -> bool:
    node = _node(_node(value).get("ColumnDef"))
    allowed = {"colname", "typeName", "is_local", "location"}
    if new_table:
        allowed.add("constraints")
    return (
        node.keys() <= allowed
        and _column_type(node.get("typeName"))
        and all(_constraint(item) for item in _items(node.get("constraints")))
    )


def _relation(value: JsonValue) -> bool:
    node = _node(value)
    return (
        node.keys() <= {"schemaname", "relname", "inh", "relpersistence", "location"}
        and node.get("schemaname") == "public"
        and node.get("relpersistence") == "p"
    )


def _add_column(value: JsonValue) -> bool:
    node = _node(_node(value).get("AlterTableCmd"))
    return (
        node.keys() <= {"subtype", "def", "behavior", "missing_ok"}
        and node.get("subtype") == "AT_AddColumn"
        and node.get("missing_ok", True) is True
        and _column(node.get("def"), new_table=False)
    )


def _index_element(value: JsonValue) -> bool:
    node = _node(_node(value).get("IndexElem"))
    return node.keys() <= {"name", "ordering", "nulls_ordering"} and "name" in node


def _create_table(node: Node) -> bool:
    elements = _items(node.get("tableElts"))
    return (
        node.keys() <= {"relation", "tableElts", "oncommit"}
        and bool(elements)
        and all(_column(item, new_table=True) or _constraint(item) for item in elements)
    )


def _add_columns(node: Node) -> bool:
    commands = _items(node.get("cmds"))
    return (
        node.keys() <= {"relation", "cmds", "objtype"}
        and node.get("objtype") == "OBJECT_TABLE"
        and bool(commands)
        and all(_add_column(item) for item in commands)
    )


def _create_index(node: Node) -> bool:
    params = _items(node.get("indexParams"))
    return (
        node.keys() <= {"relation", "idxname", "accessMethod", "indexParams"}
        and node.get("accessMethod") == "btree"
        and bool(params)
        and all(_index_element(item) for item in params)
    )


def _additive(statement: Node) -> bool:
    [(kind, payload)] = statement.items()
    node = _node(payload)
    if not _relation(node.get("relation")):
        return False
    match kind:
        case "CreateStmt":
            return _create_table(node)
        case "AlterTableStmt":
            return _add_columns(node)
        case "IndexStmt":
            return _create_index(node)
        case _:
            return False


def additive_sql(source: str) -> bool:
    tree = _TREE.validate_json(parse_sql_json(source))
    statements = _items(tree.get("stmts"))
    return bool(statements) and all(
        _additive(_node(_node(item).get("stmt"))) for item in statements
    )


def _prior_identities(repo: Path, base: str, manifest: list[str]) -> dict[str, str]:
    if _MANIFEST not in manifest:
        return {}
    source = git_probe(["show", f"{base}:{_MANIFEST}"], cwd=repo)
    if source.returncode:
        raise ValueError(f"cannot read rollback proofs at {base}: {source.stderr.strip()}")
    declarations = [
        node.value
        for node in ast.parse(source.stdout).body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id == "ROLLBACK_PROOFS"
        and isinstance(node.value, ast.Dict)
    ]
    if len(declarations) != 1:
        raise ValueError("declare ROLLBACK_PROOFS as one literal mapping")
    return _IDENTITIES.validate_python(ast.literal_eval(declarations[0]))


def _identity_changes(repo: Path, base: str) -> list[str]:
    tree = git_probe(
        ["ls-tree", "-r", "-z", "--name-only", base, "--", "migrations", _MANIFEST], cwd=repo
    )
    if tree.returncode:
        return [f"cannot list rollback proof history at {base}: {tree.stderr.strip()}"]
    paths = tree.stdout.split("\0")
    prior = _prior_identities(repo, base, paths)
    old_migrations = {migration_stem(Path(path).name) for path in paths}
    return [
        f"{name}: rollback proof identity cannot change after merge"
        for name, digest in prior.items()
        if ROLLBACK_PROOFS.get(name) != digest
    ] + [
        f"{name}: a rollback proof must ship with its first migration commit"
        for name in sorted(ROLLBACK_PROOFS.keys() - prior.keys())
        if name in old_migrations
    ]


def check_rollback_proofs(
    repo: Path,
    migrations: Path,
    baseline_sql: str,
    stamped: set[str],
    base: str | None,
) -> list[str]:
    paths = {path.stem: path for path in migrations.rglob("*.sql")}
    registered = {marker.name for marker in FORWARD_MIGRATIONS} | RESET_INVENTORY | {RESET_ANCHOR}
    errors = [] if base is None else _identity_changes(repo, base)
    for name, digest in ROLLBACK_PROOFS.items():
        path = paths.get(name)
        if path is None or name in registered:
            errors.append(f"{name}: rollback proof requires an ordinary, non-reset migration")
            continue
        sql = path.read_bytes()
        if sha256(sql).hexdigest() != digest:
            errors.append(f"{name}: SQL digest differs from its rollback-safety proof")
        try:
            if not additive_sql(sql.decode()):
                errors.append(f"{name}: rollback proof requires additive SQL")
        except ParseError as exc:
            errors.append(f"{name}: rollback proof SQL did not parse: {exc}")

    seeded = {match.group(1) for match in _SEED.finditer(baseline_sql)}
    errors.extend(
        f"{name}: baseline cannot stamp an unregistered rollback proof"
        for name in sorted(seeded - ROLLBACK_PROOFS.keys())
    )
    errors.extend(
        f"{name}: baseline must stamp the migration and rollback proof together"
        for name in sorted((stamped & ROLLBACK_PROOFS.keys()) - seeded)
    )
    return errors
