from __future__ import annotations

from pathlib import Path

import pytest

from base.daemon.endpoints import ServiceEndpoint
from base.host.env.health_ports import health_port


def test_a_healthz_url_names_the_host_the_caller_reaches_it_from() -> None:
    endpoint = ServiceEndpoint("x", 8123, Path("/run/x.pid"))
    assert endpoint.healthz_url() == "http://127.0.0.1:8123/healthz"
    assert endpoint.healthz_url("localhost") == "http://localhost:8123/healthz"


def test_a_registered_port_propagates_its_owner_failure() -> None:
    failure = ValueError("invalid owner port")

    def rejected_field(name: str) -> int | None:
        assert name == "memory_indexer_health_port"
        raise failure

    with pytest.raises(ValueError) as raised:
        health_port("memory_indexer", read_field=rejected_field)
    assert raised.value is failure
