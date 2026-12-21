from __future__ import annotations

import math
from dataclasses import dataclass
from ipaddress import IPv4Network, IPv6Network, ip_address
from pathlib import Path
from urllib.parse import urlsplit

from base.host.net.predicates import admits_plaintext_peer, is_loopback_host, is_unspecified_address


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
    if not effective.is_loopback and not config.require_cluster_token:
        raise ValueError("Non-loopback memory-search listener must set require_cluster_token=True")
    if config.require_cluster_token and config.cluster_token_file is None:
        raise ValueError("memory-search require_cluster_token requires cluster_token_file")
    if config.cluster_token_file is not None and not config.cluster_token_file.is_absolute():
        raise ValueError("memory-search cluster_token_file must be an absolute path")


def _validate_embedding(config: MemorySearchConfig) -> None:
    if config.credentials_file is not None and not config.credentials_file.is_absolute():
        raise ValueError("memory-search credentials_file must be an absolute path")
    if not math.isfinite(config.embedding_timeout_s) or config.embedding_timeout_s <= 0:
        raise ValueError("memory-search embedding_timeout_s must be finite and positive")
    if (config.embedding_endpoint is not None) != (config.embedding_model is not None):
        raise ValueError(
            "memory-search embedding_endpoint and embedding_model must be set together"
        )
    if config.embedding_endpoint is None:
        return
    _validate_embedding_endpoint(config.embedding_endpoint)
    if config.embedding_model is None or not config.embedding_model.strip():
        raise ValueError("memory-search embedding_model must be non-empty")
    if config.embedding_revision is None:
        raise ValueError(
            "memory-search embedding_revision is required when embedding_endpoint is set"
        )


def _validate_embedding_endpoint(endpoint: str) -> None:
    parsed = urlsplit(endpoint)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not parsed.path.endswith("/v1/embeddings")
    ):
        raise ValueError("memory-search embedding_endpoint must be an HTTP(S) /v1/embeddings URL")
    if not is_loopback_host(parsed.hostname) or is_unspecified_address(parsed.hostname):
        raise ValueError("memory-search embedding_endpoint must target co-located loopback")


@dataclass(frozen=True)
class MemorySearchConfig:
    home: Path
    memory_search_pidfile: Path
    memory_search_data_dir: Path
    memory_search_port: int
    memory_search_max_batch_rows: int
    embedding_name: str
    embedding_revision: str | None = None
    bind_host: str = "127.0.0.1"
    require_cluster_token: bool = False
    cluster_token_file: Path | None = None
    protected_peer_network: IPv4Network | IPv6Network | None = None
    embedding_endpoint: str | None = None
    embedding_model: str | None = None
    credentials_file: Path | None = None
    require_api_key: bool = False
    embedding_timeout_s: float = 3.0

    def __post_init__(self) -> None:
        _validate_listener(self)
        _validate_embedding(self)
