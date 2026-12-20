"""Argument validation of the memory SDK entry points (`search`)."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace

import pytest

from base.api_contracts.host.host_capability_wire import MemorySearchRead, SearchMemory
from meiva import memory as memory_plugin
from meiva.sdk_surface import process_context
from meiva.support.host_sdk import HostSDKRequest
from meiva.support.tests.host_sdk.host_sdk_stub import host_sdk_stub


@pytest.fixture
def host_requests() -> Iterator[list[HostSDKRequest]]:
    with host_sdk_stub(lambda _request: MemorySearchRead(hits=())) as stub:
        bound = process_context.current_context()
        process_context.bind_context(replace(bound, environ=stub.environ))
        try:
            yield stub.requests
        finally:
            process_context.bind_context(bound)


class TestMemoryEntries:
    def test_search_query_unwraps(self, host_requests: list[HostSDKRequest]) -> None:
        memory_plugin.search_unwrapped(("query",))  # pyright: ignore[reportArgumentType]
        assert host_requests == [SearchMemory(query="query", k=5, purpose="search")]

    def test_search_query_multi_element_type_errors(
        self, host_requests: list[HostSDKRequest]
    ) -> None:
        with pytest.raises(TypeError, match="query must be a string"):
            memory_plugin.search_unwrapped(("a", "b"))  # pyright: ignore[reportArgumentType]
        assert host_requests == []
