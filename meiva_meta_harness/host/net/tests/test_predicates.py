"""`base/host/net/predicates.py` — the dependency-free loopback predicate."""

from __future__ import annotations

from pathlib import Path

import pytest

from base.host.net.predicates import is_loopback_host


@pytest.mark.parametrize(
    "host",
    ["localhost", "LOCALHOST", "127.0.0.1", "127.1.2.3", "::1", "[::1]", "0.0.0.0", " localhost "],  # noqa: S104 — test data, classifying addresses, not binding
)
def test_loopback_hosts(host: str) -> None:
    assert is_loopback_host(host) is True


@pytest.mark.parametrize(
    "host",
    ["10.0.0.87", "10.0.0.5", "runner.overlay.example.net", "example.com", "", "128.0.0.1"],
)
def test_non_loopback_hosts(host: str) -> None:
    assert is_loopback_host(host) is False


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
