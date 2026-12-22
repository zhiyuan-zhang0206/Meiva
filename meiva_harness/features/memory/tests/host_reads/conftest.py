# meiva:note
# The host that runs the agent, as the memory plugin's reads see it: a real Unix-socket listener
# speaking the host SDK wire. A test scripts the birth chain and the search answers, and asserts
# the requests the host received.
from __future__ import annotations

import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from uuid import UUID

import pytest

from base.api_contracts.host.host_capability_wire import (
    BornAncestor,
    BornChainRead,
    MemoryHit,
    MemorySearchRead,
    ReadBornChain,
    SearchMemory,
)
from meiva.support.host_sdk import HostSDKRefusal, HostSDKRequest, HostSDKResult
from meiva.support.tests.host_sdk.host_sdk_stub import HostSDKStub, host_sdk_stub

type SearchReply = tuple[MemoryHit, ...] | HostSDKRefusal


@dataclass
class HostReads:
    chain: tuple[BornAncestor, ...] | HostSDKRefusal = ()
    workspaces: dict[UUID, str] = field(default_factory=dict[UUID, str])
    # Answered in order; the last answer repeats once the others are used.
    searches: list[SearchReply] = field(default_factory=lambda: [()])
    hold: threading.Event | None = None
    stub: HostSDKStub | None = None

    @property
    def environ(self) -> dict[str, str]:
        assert self.stub is not None
        return self.stub.environ

    @property
    def received(self) -> list[HostSDKRequest]:
        assert self.stub is not None
        return self.stub.requests

    def search_requests(self) -> list[SearchMemory]:
        return [request for request in self.received if isinstance(request, SearchMemory)]

    def answer(self, request: HostSDKRequest) -> HostSDKResult | HostSDKRefusal:
        if isinstance(request, ReadBornChain):
            if isinstance(self.chain, HostSDKRefusal):
                return self.chain
            return BornChainRead(ancestors=self.chain, workspaces=self.workspaces)
        assert isinstance(request, SearchMemory), request
        if self.hold is not None:
            self.hold.wait(timeout=5)
        reply = self.searches.pop(0) if len(self.searches) > 1 else self.searches[0]
        if isinstance(reply, HostSDKRefusal):
            return reply
        return MemorySearchRead(hits=reply)


@pytest.fixture
def host() -> Iterator[HostReads]:
    reads = HostReads()
    with host_sdk_stub(reads.answer) as stub:
        reads.stub = stub
        yield reads
