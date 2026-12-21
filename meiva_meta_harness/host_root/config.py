"""Configuration loading and bearer-token reading for `meiva-root`."""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from ipaddress import ip_address, ip_network
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.net.predicates import admits_plaintext_peer
from meiva_meta_harness.host.host_bootstrap import DEFAULT_HOST_PORT, meiva_token_file
from meiva_meta_harness.host_deploy import (
    LocalDeployConfig,
    read_deploy_host_inputs,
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


def validate_host_name(raw: str) -> str:
    """Validate a configured cluster host name using the shared deployment rule."""
    return validate_node_name(raw)


def root_plist_label(node: str) -> str:
    """LaunchAgent label for a node's resident `meiva-root` supervisor."""
    return f"io.meiva.root.{validate_node_name(node)}"


def root_systemd_unit_name(node: str) -> str:
    """Systemd user unit filename for a Linux node's resident `meiva-root` supervisor."""
    return f"meiva-root-{validate_node_name(node)}.service"


def _parse_port(value: object, *, field: str, config_path: Path) -> int:
    if type(value) is not int or not 1 <= value <= 65535:
        raise ValueError(f"{config_path} {field} must be an integer port in 1..65535")
    return value


def _parse_peer_bind(
    doc: dict[str, object], *, config_path: Path, root_port: int
) -> tuple[str, int | None]:
    peer = doc.get("peer")
    if peer is None:
        return "127.0.0.1", None
    if not is_object_dict(peer):
        raise ValueError(f"{config_path} peer must be a JSON object")
    peer_port: int | None = None
    if "port" in peer and peer["port"] is not None:
        peer_port = _parse_port(peer["port"], field="peer.port", config_path=config_path)
        if root_port == peer_port:
            raise ValueError(f"deploy.root_port ({root_port}) must differ from peer.port")
    raw_host = peer.get("host", "127.0.0.1")
    if not isinstance(raw_host, str) or not raw_host.strip():
        raise ValueError(f"{config_path} peer.host must be a non-empty IP literal")
    address = ip_address(raw_host.strip())
    raw_net = peer.get("protected_peer_network")
    network = None
    if raw_net is not None:
        if not isinstance(raw_net, str) or not raw_net.strip():
            raise ValueError(f"{config_path} peer.protected_peer_network must be a CIDR string")
        network = ip_network(raw_net.strip(), strict=False)
    if not admits_plaintext_peer(address, network):
        raise ValueError(
            f"{config_path} peer.host {raw_host!r} is neither loopback nor inside protected_peer_network"
        )
    return raw_host.strip(), peer_port


def _parse_harness_executable(doc: dict[str, object], *, config_path: Path) -> Path | None:
    raw = doc.get("meiva_harness_executable")
    if raw is None:
        return None
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError(f"{config_path} meiva_harness_executable must be an absolute path")
    path = Path(raw)
    if not path.is_absolute():
        raise ValueError(f"{config_path} meiva_harness_executable must be an absolute path")
    return path


def _validate_distinct_ports(
    root_port: int,
    *,
    local_port: int,
    browser_port: int,
    web_port: int,
    peer_port: int | None,
) -> None:
    conflicts = [
        ("port", local_port),
        ("deploy.browser_port", browser_port),
        ("deploy.web_port", web_port),
    ]
    if peer_port is not None:
        conflicts.append(("peer.port", peer_port))
    for name, port in conflicts:
        if root_port == port:
            raise ValueError(f"deploy.root_port ({root_port}) must be distinct from {name}")


def load_root_config(host_home: Path, *, user_home: Path) -> RootConfig:
    """Load and validate `meiva-root` configuration from `<host_home>/host.json`."""
    resolved_host = host_home.resolve()
    resolved_user = user_home.resolve()
    config_path = resolve_host_config_path(resolved_host)
    if not config_path.is_file():
        raise ValueError(f"Host config does not exist: {config_path}")
    parsed = object_of(json.loads, config_path.read_text(encoding="utf-8"))
    if not is_object_dict(parsed):
        raise ValueError(f"{config_path} is not a JSON object")
    inputs = read_deploy_host_inputs(config_path, home=resolved_host)
    node = validate_node_name(inputs.node)
    local_port = _parse_port(
        parsed.get("port", DEFAULT_HOST_PORT), field="port", config_path=config_path
    )
    deploy = inputs.deploy
    bind_host, peer_port = _parse_peer_bind(
        parsed, config_path=config_path, root_port=deploy.root_port
    )
    _validate_distinct_ports(
        deploy.root_port,
        local_port=local_port,
        browser_port=deploy.browser_port,
        web_port=deploy.web_port,
        peer_port=peer_port,
    )
    return RootConfig(
        node=node,
        host_home=resolved_host,
        user_home=resolved_user,
        meiva_home=deploy.meiva_home_for(user_home=resolved_user).resolve(),
        config_path=config_path,
        agents_dir=resolved_user / "Library" / "LaunchAgents",
        local_port=local_port,
        bind_host=bind_host,
        root_port=deploy.root_port,
        deploy=deploy,
        credentials_file=inputs.credentials_file,
        memory_search_uri=inputs.memory_search_uri,
        meiva_harness_executable=_parse_harness_executable(parsed, config_path=config_path),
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
    "load_root_config",
    "read_bearer_token",
    "root_plist_label",
    "root_systemd_unit_name",
    "validate_host_name",
]
