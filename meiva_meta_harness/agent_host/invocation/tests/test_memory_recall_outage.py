"""An unreachable `memory-search` service, from an Agent's input to the HTTP request."""

from __future__ import annotations

import asyncio
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.host.host_capability_wire import MemoryHit
from base.api_contracts.memory_search import MemoryContextBlock
from base.clock.tests.fakes import system_clock
from meiva_meta_harness.agent_host.invocation.composer.input_context import SessionContext
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.memory import (
    MemoryAccess,
    SemanticMemory,
    search_memory_with_deadline,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.reads import memory_hits
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.hosted_memory import AncestorChain, HostedMemory
from meiva_meta_harness.agent_host.invocation.provider.context_window import ContextWindow
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import HostInboundFact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER


class _Wake:
    def wake(self, agent: UUID) -> None:
        del agent


async def _no_ancestors() -> AncestorChain:
    return AncestorChain()


async def _no_compaction() -> None:
    return None


async def test_inputs_stop_waiting_for_an_unreachable_service_and_searches_on_demand_do_not(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    requests: list[str] = []

    async def unreachable(request: httpx.Request) -> httpx.Response:
        requests.append(request.url.path)
        _ = await asyncio.Event().wait()
        raise AssertionError(request)

    shared = home / "shared"
    shared.mkdir()
    access = MemoryAccess(
        shared,
        semantic=SemanticMemory("http://memory-search", transport=httpx.MockTransport(unreachable)),
    )

    async def search(
        query: str,
        *,
        k: int,
        exclude: tuple[str, ...],
        context_blocks: tuple[MemoryContextBlock, ...],
        deadline_s: float,
    ) -> tuple[MemoryHit, ...]:
        rows = await search_memory_with_deadline(
            access,
            query,
            k=k,
            purpose="recall",
            exclude=exclude,
            context_blocks=context_blocks,
            deadline_s=deadline_s,
        )
        return memory_hits(rows, k=k)

    (home / str(AGENT)).mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, agent: agent == AGENT, _Wake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    exe = home / "claude"
    _ = exe.write_text("#!/bin/sh\nexit 0\n")
    exe.chmod(0o755)
    profile = HostHarnessConfig(
        Harness.CLAUDE_CODE,
        home,
        {"HOME": str(home)},
        exe,
        home,
        meiva_home=home / "meiva-home",
        settings=prompt_settings(
            passive_memory_recall_enabled=True, memory_recall_deadline_seconds=0.02
        ),
    )
    context = input_context(writes, system_clock())
    session = SessionContext(ContextWindow(resumed=True))

    async def receive(text: str) -> None:
        accepted = writes.accept(
            InboundRequest(
                AGENT, OriginPrincipal("user:fixture"), OperationKey(text), InboxKind.USER, text
            )
        )
        fact = HostInboundFact(accepted.receipt, InboxKind.USER, text, None, InboxDelivery.STEER)
        turn = HarnessTurn(
            text, (fact,), hosted_context=HostedMemory("mini", shared, _no_ancestors, search)
        )
        _ = await context.lead(session, turn, profile, _no_compaction)

    inputs = 10
    for number in range(inputs):
        await receive(f"Question {number}")
    searched = len(requests)
    assert 0 < searched < inputs

    with pytest.raises(TimeoutError):
        _ = await search_memory_with_deadline(access, "on demand", k=3, deadline_s=0.02)
    assert len(requests) == searched + 1
