from __future__ import annotations

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.fleet_services import FleetServices, parse_services

_REV = "a" * 64
_HOSTS = {"air", "mini", "studio"}
_RAW: dict[str, object] = {
    "memory": {
        "search_host": "air",
        "indexer_host": "air",
        "embeddinggemma": {
            "host": "mini",
            "address": "mini.tailnet",
            "model_path": "/models/gemma",
            "revision": _REV,
            "cache_dir": "/cache/gemma",
            "device": "cpu",
            "max_input_length": 512,
            "bind_host": "0.0.0.0",  # noqa: S104
        },
    },
}


def _memory() -> dict[str, object]:
    return TypeAdapter(dict[str, object]).validate_python(_RAW["memory"])


def test_parse_services_is_optional_and_closed() -> None:
    assert parse_services(None, _HOSTS) == FleetServices()
    for bad in (
        {"lgtm_host": "air"},
        {"memory": _memory(), "extra": 1},
        {"memory": {**_memory(), "search_host": "ghost"}},
    ):
        with pytest.raises(ValueError, match=r"fleet host|Unknown keys"):
            _ = parse_services(bad, _HOSTS)


def test_remote_indexer_requires_search_address() -> None:
    memory = {**_memory(), "indexer_host": "studio"}
    with pytest.raises(ValueError, match="search_address"):
        _ = parse_services({"memory": memory}, _HOSTS)
