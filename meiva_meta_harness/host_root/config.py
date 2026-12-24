"""Configuration loading and bearer-token reading for `meiva-root`."""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Self

from meiva_meta_harness.fleet.config import read_fleet_bootstrap
from meiva_meta_harness.host.host_bootstrap import meiva_token_file
from meiva_meta_harness.host_deploy import (
    LocalDeployConfig,
    resolve_host_config_path,
    validate_node_name,
)

_MAX_TOKEN_BYTES = 1024


@dataclass(frozen=True, slots=True)
class RootConfig:
    """Validated local bootstrap configuration for the `meiva-root` daemon."""

    node: str
    host_home: Path
    user_home: Path
    meiva_home: Path
    config_path: Path
    agents_dir: Path
    local_port: int
    bind_host: str
    root_port: int
    deploy: LocalDeployConfig
    credentials_file: Path | None
    memory_search_uri: str | None
    meiva_harness_executable: Path | None
    peer_endpoints: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class RootHost:
    """The Host that this meiva-root looks after: what stays the same while the root runs.

    Everything else in `host.json` is read anew by the operation that needs it, and what runs is
    asked of the installed services. So an edit changes neither what a stop stops nor what the status
    reads, also after the root itself restarted.
    """

    node: str
    host_home: Path
    user_home: Path
    agents_dir: Path
    read: Callable[[], RootConfig]

    @classmethod
    def of(cls, config: RootConfig, read: Callable[[], RootConfig]) -> Self:
        return cls(config.node, config.host_home, config.user_home, config.agents_dir, read)

    def wanted(self) -> RootConfig:
        """What `host.json` says now, in full before anything is changed."""
        config = self.read()
        if config.node != self.node:
            raise ValueError(
                f"host.json names this host {config.node}, but its services and meiva-root were "
                f"installed as {self.node}"
            )
        return config


def validate_host_name(raw: str) -> str:
    """Validate a configured cluster host name using the shared deployment rule."""
    return validate_node_name(raw)


def root_plist_label(node: str) -> str:
    """LaunchAgent label for a node's resident `meiva-root` supervisor."""
    return f"meiva.root.{validate_node_name(node)}"


def root_systemd_unit_name(node: str) -> str:
    """Systemd user unit filename for a Linux node's resident `meiva-root` supervisor."""
    return f"meiva-root-{validate_node_name(node)}.service"


def load_root_config(host_home: Path, *, user_home: Path) -> RootConfig:
    """Load `meiva-root` configuration from the Host bootstrap in `<host_home>/host.json`."""
    resolved_host = host_home.resolve()
    resolved_user = user_home.resolve()
    config_path = resolve_host_config_path(resolved_host)
    if not config_path.is_file():
        raise ValueError(f"Host config does not exist: {config_path}")
    bootstrap = read_fleet_bootstrap(config_path, home=resolved_host)
    deploy = bootstrap.deploy
    if deploy is None:
        raise ValueError(f"{config_path} has no deploy section")
    for name, port in (("browser_port", deploy.browser_port), ("web_port", deploy.web_port)):
        if deploy.root_port == port:
            raise ValueError(f"deploy.root_port ({port}) must be distinct from deploy.{name}")
    peer = bootstrap.peer
    credentials = bootstrap.credentials_file
    return RootConfig(
        node=validate_node_name(bootstrap.node),
        host_home=resolved_host,
        user_home=resolved_user,
        meiva_home=deploy.meiva_home_for(user_home=resolved_user).resolve(),
        config_path=config_path,
        agents_dir=resolved_user / "Library" / "LaunchAgents",
        local_port=bootstrap.port,
        bind_host="127.0.0.1" if peer is None else peer.host,
        root_port=deploy.root_port,
        deploy=deploy,
        credentials_file=None if credentials is None else (resolved_host / credentials).resolve(),
        memory_search_uri=bootstrap.memory_search_uri,
        meiva_harness_executable=bootstrap.meiva_harness_executable,
        peer_endpoints={} if peer is None else peer.endpoints,
    )


def read_bearer_token(host_home: Path) -> str | None:
    """Read `<host_home>/meiva.token` strictly; return None if missing, unsafe, or unreadable."""
    token_path = meiva_token_file(host_home)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(token_path, flags)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode) or (info.st_mode & 0o077):
                return None
            raw = handle.read(_MAX_TOKEN_BYTES + 1)
    except OSError:
        return None
    if len(raw) > _MAX_TOKEN_BYTES:
        return None
    try:
        token = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        return None
    if not token or any(ch.isspace() for ch in token):
        return None
    return token


__all__ = [
    "RootConfig",
    "RootHost",
    "load_root_config",
    "read_bearer_token",
    "root_plist_label",
    "root_systemd_unit_name",
    "validate_host_name",
]
