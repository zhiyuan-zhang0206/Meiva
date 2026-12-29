# meiva:link mmhr/agent_host/lifecycle/docs/host-registry.md
"""Seed a fresh node's `state/host.db` Agent registry from its `host.json` bootstrap.

`host.json` is the closed node bootstrap only. A new home gets its registry (tables, marker
and optional configured Agents) here or through the offline
`host_runtime.birth` command, which seeds an empty registry when it enrolls its first Agent.
Existing hosts already carry their imported registry.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path

from pydantic import TypeAdapter

from base.paths.home import resolve_meiva_home
from mmhr.agent_host.lifecycle.instance import HeldInstanceLock

from ..config import (
    AgentConfig,
    HostConfig,
    read_bootstrap_config,
    read_host_json,
    require_directory,
)
from ..registry_store import RegistryConflictError, read_stored_registry
from .host_registry import HostRegistry

__all__ = ["seed_registry"]

_SEED_KEYS = frozenset({"agents"})


def seed_registry(
    home: Path,
    config_path: Path,
    *,
    darwin: bool,
    meiva_home: Path,
    seed: Path | None = None,
) -> Path:
    """Create a fresh host.db Agent registry; return the canonical home."""
    resolved = require_directory(home)
    _ = read_bootstrap_config(config_path, home=resolved)
    lock = HeldInstanceLock(resolved)
    try:
        locked = lock.claim_host_home()
        raw = read_host_json(config_path, home=locked)
        registry = HostRegistry(
            locked, meiva_home=meiva_home, darwin=darwin, now=lambda: datetime.now(UTC)
        )
        if read_stored_registry(registry.database) is not None:
            raise RegistryConflictError("the Agent registry is already seeded")
        registry.seed(
            source_sha256=hashlib.sha256(raw).hexdigest(),
            agents=_seed_content(config_path, seed, home=locked),
        )
    finally:
        lock.close()
    return locked


def _seed_content(config_path: Path, seed: Path | None, *, home: Path) -> list[AgentConfig]:
    if seed is None:
        return []
    document = TypeAdapter(dict[str, object]).validate_json(seed.read_bytes())
    unknown = set(document) - _SEED_KEYS
    if unknown:
        raise ValueError(f"unknown registry seed keys: {sorted(unknown)}")
    bootstrap = read_bootstrap_config(config_path, home=home)
    merged = HostConfig.model_validate_json(
        json.dumps({**bootstrap.model_dump(mode="json", exclude_unset=True), **document})
    )
    return merged.agents


class _Arguments(argparse.Namespace):
    home: Path
    config: Path
    seed: Path | None


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Seed a fresh node's host.db Agent registry from its host.json bootstrap."
    )
    _ = parser.add_argument("--home", type=Path, required=True)
    _ = parser.add_argument("--config", type=Path, required=True)
    _ = parser.add_argument(
        "--seed",
        type=Path,
        default=None,
        help="Optional JSON file with initial agents",
    )
    args = _Arguments()
    _ = parser.parse_args(namespace=args)
    locked = seed_registry(
        args.home,
        args.config,
        meiva_home=resolve_meiva_home().resolve(),
        darwin=sys.platform == "darwin",
        seed=args.seed,
    )
    _ = sys.stdout.write(json.dumps({"home": str(locked), "seeded": True}) + "\n")


if __name__ == "__main__":
    main()
