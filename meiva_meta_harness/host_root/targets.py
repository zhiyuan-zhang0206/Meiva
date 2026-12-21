"""Target resolution for local and remote `meiva-root` endpoints from `host.json`."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

import httpx

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

from .config import RootConfig, load_root_config, read_bearer_token, validate_host_name


@dataclass(frozen=True, slots=True)
class RootTarget:
    """One authenticated `meiva-root` HTTP endpoint."""

    node: str
    base_url: str
    token: str
    root_port: int
    is_local: bool


def parse_host_selector(raw_values: Sequence[str] | None) -> tuple[str, ...] | None:
    """Parse repeatable or comma-separated `--hosts` values, deduplicating in order."""
    if raw_values is None:
        return None
    selected: list[str] = []
    for raw in raw_values:
        parts = [part.strip() for part in raw.split(",")]
        if not parts or any(not part for part in parts):
            raise ValueError(f"Invalid --hosts selector: {raw!r}")
        for part in parts:
            node = validate_host_name(part)
            if node not in selected:
                selected.append(node)
    if not selected:
        raise ValueError("--hosts must name at least one host")
    return tuple(selected)


def _require_token(host_home: Path) -> str:
    token = read_bearer_token(host_home)
    if token is None:
        raise RuntimeError(
            f"Bearer token unavailable at {host_home / 'meiva.token'}: "
            "ensure it exists as a regular owner-only (0600) file with a single token."
        )
    return token


def _root_url(host: str, port: int) -> str:
    return str(httpx.URL(scheme="http", host=host, port=port)).rstrip("/")


def _peer_root_url(node: str, raw_endpoint: object, *, root_port: int, config_path: Path) -> str:
    if not isinstance(raw_endpoint, str) or not raw_endpoint.strip():
        raise ValueError(f"{config_path} peer.endpoints[{node!r}] must be a non-empty URL string")
    parsed = httpx.URL(raw_endpoint.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.host:
        raise ValueError(
            f"{config_path} peer.endpoints[{node!r}] must be an http(s) URL with a host: "
            f"{raw_endpoint!r}"
        )
    return str(parsed.copy_with(port=root_port, path="", query=None, fragment=None)).rstrip("/")


def _local_target(config: RootConfig, token: str) -> RootTarget:
    return RootTarget(
        node=config.node,
        base_url=_root_url(config.bind_host, config.root_port),
        token=token,
        root_port=config.root_port,
        is_local=True,
    )


def resolve_local_root_target(host_home: Path, *, user_home: Path) -> RootTarget:
    """Resolve the local host's `meiva-root` endpoint and bearer token from `host.json`."""
    config = load_root_config(host_home, user_home=user_home)
    token = _require_token(config.host_home)
    return _local_target(config, token)


def _read_peer_endpoints(config: RootConfig) -> dict[str, str]:
    parsed = object_of(json.loads, config.config_path.read_text(encoding="utf-8"))
    if not is_object_dict(parsed):
        raise ValueError(f"{config.config_path} is not a JSON object")
    peer = parsed.get("peer")
    if peer is None:
        return {}
    if not is_object_dict(peer):
        raise ValueError(f"{config.config_path} peer must be a JSON object")
    raw_endpoints = peer.get("endpoints")
    if raw_endpoints is None:
        return {}
    if not is_object_dict(raw_endpoints):
        raise ValueError(f"{config.config_path} peer.endpoints must be a JSON object")
    resolved: dict[str, str] = {}
    for raw_name, raw_url in raw_endpoints.items():
        node = validate_host_name(raw_name)
        if node == config.node:
            continue
        resolved[node] = _peer_root_url(
            node, raw_url, root_port=config.root_port, config_path=config.config_path
        )
    return resolved


def resolve_fleet_root_targets(
    host_home: Path,
    *,
    user_home: Path,
    hosts: Sequence[str] | None = None,
) -> tuple[RootTarget, ...]:
    """Resolve local and peer `meiva-root` targets from `host.json` (fail-closed on unknown hosts)."""
    config = load_root_config(host_home, user_home=user_home)
    token = _require_token(config.host_home)
    all_targets: dict[str, RootTarget] = {config.node: _local_target(config, token)}
    for node, base_url in sorted(_read_peer_endpoints(config).items()):
        all_targets[node] = RootTarget(
            node=node,
            base_url=base_url,
            token=token,
            root_port=config.root_port,
            is_local=False,
        )
    if hosts is None:
        return tuple(all_targets.values())
    if not hosts:
        raise ValueError("--hosts must name at least one host")
    selected_names = tuple(dict.fromkeys(validate_host_name(name) for name in hosts))
    unknown = [name for name in selected_names if name not in all_targets]
    if unknown:
        known = ", ".join(sorted(all_targets))
        raise ValueError(f"Unknown host(s): {', '.join(unknown)} (configured: {known})")
    return tuple(all_targets[name] for name in selected_names)


__all__ = [
    "RootTarget",
    "parse_host_selector",
    "resolve_fleet_root_targets",
    "resolve_local_root_target",
]
