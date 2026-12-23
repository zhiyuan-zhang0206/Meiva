"""`base/host/net/predicates.py` — the dependency-free loopback predicate."""

from __future__ import annotations

from pathlib import Path


def test_predicates_import_only_the_standard_library() -> None:
    """predicates must stay dependency-free so address validation can run before a
    host has built its configuration."""
    import ast

    src = Path(__file__).resolve().parents[4] / "base" / "host" / "net" / "predicates.py"
    tree = ast.parse(src.read_text())
    imported = {
        node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module
    } | {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    assert imported <= {"__future__", "ipaddress"}, imported
