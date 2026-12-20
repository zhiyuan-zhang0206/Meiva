"""Placement of Host services and the Meiva Harness memory indexer."""

from __future__ import annotations

from pathlib import Path

__all__ = ["build", "unit_of"]

_MMH = "meiva_meta_harness"
_MH = "meiva_harness"
_MMH_SERVICES = frozenset(
    {
        "agent_host",
        "browser_http",
        "derived",
        "desktop",
        "entrypoints",
        "external_bridge",
        "host_deploy",
        "pty_sessions",
    }
)
_GROUPS = frozenset({"derived", "desktop", "entrypoints"})
_EXTERNAL_MCP = f"{_MMH}.browser_http.external_mcp"
_INDEXER = f"{_MH}.derived.memory_indexer"


def unit_of(parts: list[str]) -> str:
    """Return the service containing a module, or its application package."""
    if parts[:3] == [_MH, "derived", "memory_indexer"]:
        return _INDEXER
    if parts[:3] == [_MMH, "browser_http", "external_mcp"]:
        return _EXTERNAL_MCP
    if parts[0] == _MMH and len(parts) > 1 and parts[1] in _MMH_SERVICES:
        depth = 3 if parts[1] in _GROUPS and len(parts) > 2 else 2
        return ".".join(parts[:depth])
    return parts[0]


def build(repo: Path) -> set[str]:
    """Enumerate the physically present service units in the two packages."""
    units: set[str] = set()
    for service in _MMH_SERVICES:
        directory = repo / _MMH / service
        if not directory.is_dir():
            continue
        if service not in _GROUPS:
            units.add(f"{_MMH}.{service}")
            continue
        for path in directory.iterdir():
            if path.name in {"docs", "tests"} or path.name.startswith("_"):
                continue
            if path.is_dir() or path.suffix == ".py":
                units.add(f"{_MMH}.{service}.{path.stem}")
    if (repo / _MMH / "browser_http" / "external_mcp").is_dir():
        units.add(_EXTERNAL_MCP)
    if (repo / _MH / "derived" / "memory_indexer").is_dir():
        units.add(_INDEXER)
    return units
