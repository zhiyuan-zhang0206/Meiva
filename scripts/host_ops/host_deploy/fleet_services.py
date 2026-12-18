"""The fleet config's optional top-level `services` object: which host runs which memory sidecar.

    "services": {
      "memory": {
        "search_host": "laptop-air", "indexer_host": "laptop-air",
        "embeddinggemma": {"host": "main-mini", "address": "main-mini", "model_path": "...", ...}
      }
    }

It is parsed and validated so a fleet config that carries it still loads; no deploy step acts on
it. Everything here is pure: it parses, it never touches a host.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict
from services.derived.embeddinggemma.config import ServerConfig
from services.derived.embeddinggemma.contract import (
    DEFAULT_MODEL,
    DEFAULT_PORT,
    parse_device,
    require_artifact_sha256,
)

_ADDRESS = re.compile(r"[A-Za-z0-9._-]+")


@dataclass(frozen=True, slots=True)
class EmbeddingGemmaPlacement:
    host: str
    address: str
    server: ServerConfig


@dataclass(frozen=True, slots=True)
class MemoryPlacement:
    search_host: str
    indexer_host: str
    search_address: str
    embeddinggemma: EmbeddingGemmaPlacement
    memory_dir: str | None = None


@dataclass(frozen=True, slots=True)
class FleetServices:
    memory: MemoryPlacement | None = None


def _text(raw: Mapping[str, object], key: str, where: str) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip() or "\n" in value:
        raise ValueError(f"{where}.{key} must be a non-empty single-line string")
    return value.strip()


def _int(raw: Mapping[str, object], key: str, where: str, default: int | None = None) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{where}.{key} must be a positive integer")
    return value


def _known(name: str, hosts: Collection[str], where: str) -> str:
    if name not in hosts:
        raise ValueError(f"{where} names {name!r}, which is not a fleet host")
    return name


def _closed(raw: Mapping[str, object], allowed: set[str], where: str) -> None:
    if unknown := sorted(set(raw) - allowed):
        raise ValueError(f"Unknown keys in {where}: {', '.join(unknown)}")


def _parse_embeddinggemma(raw: object, hosts: Collection[str]) -> EmbeddingGemmaPlacement:
    where = "services.memory.embeddinggemma"
    if not is_object_dict(raw):
        raise ValueError(f"{where} must be a JSON object")
    _closed(
        raw,
        {"host", "address", "model_path", "revision", "cache_dir", "device", "max_input_length",
         "port", "bind_host", "require_api_key"},
        where,
    )  # fmt: skip
    host = _known(_text(raw, "host", where), hosts, f"{where}.host")
    address = _text(raw, "address", where)
    if _ADDRESS.fullmatch(address) is None:
        raise ValueError(f"{where}.address must be a bare host name or address")
    requires_key = raw.get("require_api_key", False)
    if not isinstance(requires_key, bool):
        raise TypeError(f"{where}.require_api_key must be a boolean")
    server = ServerConfig(
        model_path=_text(raw, "model_path", where),
        device=parse_device(_text(raw, "device", where)),
        revision=require_artifact_sha256(_text(raw, "revision", where)),
        model=DEFAULT_MODEL,
        cache_dir=_text(raw, "cache_dir", where),
        max_input_length=_int(raw, "max_input_length", where),
        bind_host=_text(raw, "bind_host", where),
        port=_int(raw, "port", where, DEFAULT_PORT),
        litert_path=None,
        require_api_key=requires_key,
    )
    return EmbeddingGemmaPlacement(host, address, server)


def parse_services(raw: object, hosts: Collection[str]) -> FleetServices:
    if raw is None:
        return FleetServices()
    if not is_object_dict(raw):
        raise ValueError("Fleet config 'services' must be a JSON object")
    _closed(raw, {"memory"}, "services")
    memory_raw = raw.get("memory")
    if memory_raw is None:
        return FleetServices()
    if not is_object_dict(memory_raw):
        raise ValueError("services.memory must be a JSON object")
    where = "services.memory"
    _closed(
        memory_raw,
        {"search_host", "indexer_host", "search_address", "memory_dir", "embeddinggemma"},
        where,
    )
    search_host = _known(_text(memory_raw, "search_host", where), hosts, f"{where}.search_host")
    indexer_host = _known(_text(memory_raw, "indexer_host", where), hosts, f"{where}.indexer_host")
    if "search_address" in memory_raw:
        search_address = _text(memory_raw, "search_address", where)
    elif search_host == indexer_host:
        search_address = "127.0.0.1"
    else:
        raise ValueError(f"{where}.search_address is required when the indexer runs elsewhere")
    memory = MemoryPlacement(
        search_host,
        indexer_host,
        search_address,
        _parse_embeddinggemma(memory_raw.get("embeddinggemma"), hosts),
        _text(memory_raw, "memory_dir", where) if "memory_dir" in memory_raw else None,
    )
    return FleetServices(memory)
