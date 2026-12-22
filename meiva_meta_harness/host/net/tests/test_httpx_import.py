"""HTTPX public APIs remain usable after a fresh host-network import."""

from __future__ import annotations

from meiva_meta_harness.host.net.tests.resilience_process import report


def test_httpx_sync_and_async_transports_after_host_network_import() -> None:
    assert report("transports")["transport_ok"] is True
