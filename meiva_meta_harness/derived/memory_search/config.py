from __future__ import annotations

import math
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address
from pathlib import Path

from base.host.net.predicates import admits_plaintext_peer

DEFAULT_EMBEDDING_TIMEOUT_S = 8.0


def _validate_listener(config: MemorySearchConfig) -> None:
    try:
        address = ip_address(config.bind_host)
    except ValueError as exc:
        raise ValueError(
            f"memory-search bind_host must be an IP literal: {config.bind_host!r}"
        ) from exc
    if not admits_plaintext_peer(address, config.protected_peer_network):
        raise ValueError(
            "Plaintext memory-search listener must bind to loopback or its protected peer network"
        )
    effective = (
        address.ipv4_mapped if address.version == 6 and address.ipv4_mapped is not None else address
    )
    if not effective.is_loopback and not config.require_auth:
        raise ValueError("Non-loopback memory-search listener must set require_auth=True")
    if config.require_auth and config.token_file is None:
        raise ValueError("memory-search require_auth requires token_file")
    if config.token_file is not None and not config.token_file.is_absolute():
        raise ValueError("memory-search token_file must be an absolute path")


def _validate_embedding(config: MemorySearchConfig) -> None:
    if config.credentials_file is not None and not config.credentials_file.is_absolute():
        raise ValueError("memory-search credentials_file must be an absolute path")
    if not math.isfinite(config.embedding_timeout_s) or config.embedding_timeout_s <= 0:
        raise ValueError("memory-search embedding_timeout_s must be finite and positive")


@dataclass(frozen=True)
class MemorySearchConfig:
    home: Path
    memory_search_pidfile: Path
    memory_search_data_dir: Path
    memory_search_port: int
    memory_search_max_batch_rows: int
    bind_host: str = "127.0.0.1"
    require_auth: bool = False
    token_file: Path | None = None
    protected_peer_network: IPv4Network | IPv6Network | None = None
    credentials_file: Path | None = None
    require_api_key: bool = False
    embedding_timeout_s: float = DEFAULT_EMBEDDING_TIMEOUT_S

    def __post_init__(self) -> None:
        _validate_listener(self)
        _validate_embedding(self)
