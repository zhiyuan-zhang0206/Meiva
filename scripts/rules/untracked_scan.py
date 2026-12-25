"""Pure stdlib AST fallback for untracked `.py` files not yet indexed by `meizel facts`.

`meizel facts --lang python --json` indexes git-tracked paths only. Before `git add`,
`TypeScanContext.scan` delegates untracked working-tree modules here to preserve local
`if TYPE_CHECKING:` and direct `Import`/`ImportFrom` boundary enforcement.
"""

from __future__ import annotations

import ast
from collections.abc import Collection, Mapping

from scripts.rules.contracts import ImportFact

_TYPE_CHECKING_MESSAGE = (
    "`if TYPE_CHECKING:` is banned — import the real type at its light owner. Runtime type-hint "
    "introspection cannot resolve a type-only import; keep heavy construction in its factory "
    "rather than hiding its type. Why: this is an application, not a library: every dependency "
    "loads on the runtime path anyway, so the guard saves no work here and costs the annotations "
    "— the checker reads a type the running process never imported, and whoever guards here owns "
    "a type nothing outside the checker can produce. See docs/conventions/python-conventions.md "
    "(no `if TYPE_CHECKING:`)."
)


def type_checking_in_scope(rel_path: str, packages: tuple[str, ...]) -> bool:
    """Whether `rel_path` is governed by the `if TYPE_CHECKING:` ban."""
    return rel_path == "conftest.py" or (
        rel_path.endswith(".py")
        and not rel_path.rsplit("/", 1)[-1].startswith("test_")
        and rel_path.split("/", 1)[0] in packages
    )


def _dotted_name(node: ast.expr, aliases: Mapping[str, str]) -> str | None:
    if isinstance(node, ast.Name):
        return aliases.get(node.id, node.id)
    if isinstance(node, ast.Attribute):
        prefix = _dotted_name(node.value, aliases)
        return f"{prefix}.{node.attr}" if prefix is not None else None
    return None


def _import_aliases(tree: ast.Module) -> dict[str, str]:
    aliases: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                local = alias.asname or alias.name.split(".", 1)[0]
                aliases[local] = alias.name if alias.asname else local
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            for alias in node.names:
                if alias.name != "*":
                    aliases[alias.asname or alias.name] = f"{node.module}.{alias.name}"
    return aliases


def untracked_tc_errors(
    rel: str, tree: ast.Module, allowed: frozenset[str], packages: tuple[str, ...]
) -> list[str]:
    """Check `if TYPE_CHECKING:` occurrences in an untracked Python module."""
    if rel in allowed or not type_checking_in_scope(rel, packages):
        return []
    aliases = _import_aliases(tree)
    lines = sorted(
        {
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.If)
            and _dotted_name(node.test, aliases) == "typing.TYPE_CHECKING"
        }
    )
    return [f"{rel}:{line}: {_TYPE_CHECKING_MESSAGE}" for line in lines]


def _resolve_module(dotted: str, admitted: Collection[str]) -> str | None:
    base = dotted.replace(".", "/")
    return next((p for p in (f"{base}.py", f"{base}/__init__.py") if p in admitted), None)


def _import_from_facts(
    rel: str, node: ast.ImportFrom, pkg_parts: list[str], admitted: Collection[str]
) -> list[ImportFact]:
    if node.level > 0:
        up = node.level - 1
        if up > len(pkg_parts):
            return []
        prefix = ".".join(pkg_parts[: len(pkg_parts) - up])
        module = f"{prefix}.{node.module}" if prefix and node.module else (node.module or prefix)
    else:
        module = node.module or ""
    if not module:
        return []
    facts: list[ImportFact] = []
    pkg_names: list[str] = []
    for alias in node.names:
        if (sub := _resolve_module(f"{module}.{alias.name}", admitted)) is not None:
            facts.append(ImportFact(rel, sub, node.lineno, ()))
        elif alias.name != "*":
            pkg_names.append(alias.name)
    if pkg_names and (dst := _resolve_module(module, admitted)) is not None:
        facts.append(ImportFact(rel, dst, node.lineno, tuple(pkg_names)))
    return facts


def untracked_import_facts(
    rel: str, tree: ast.Module, admitted: Collection[str]
) -> list[ImportFact]:
    """Resolve direct imports for working-tree files not yet present in `git ls-files`."""
    facts: list[ImportFact] = []
    pkg_parts = rel.split("/")[:-1]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            facts.extend(
                ImportFact(rel, dst, node.lineno, ())
                for alias in node.names
                if (dst := _resolve_module(alias.name, admitted)) is not None
            )
        elif isinstance(node, ast.ImportFrom):
            facts.extend(_import_from_facts(rel, node, pkg_parts, admitted))
    return facts
