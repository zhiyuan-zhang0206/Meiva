from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID

from base.agents.messages.reply_intent import DISPLAY_TO_USER, HIDE_FROM_USER
from base.api_contracts.agent_contract import Harness
from base.api_contracts.harness.arp.events import ArpEvent, TurnCompleted
from base.clock.tests.fakes import system_clock
from base.lm.harness import FileSessionRegistry, HarnessSession, SessionRecord
from base.paths import harness_sessions_dir
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.host_projection import ExternalRecordSource
from meiva_meta_harness.agent_host.invocation.harness_process_store import read_harness_process
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    ExternalHarnessHandoff,
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
    PreviousTurn,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
)
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)


class _Wake:
    def wake(self, agent: UUID) -> None:
        assert agent == AGENT


def _activate(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir()
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _configured(home: Path) -> tuple[HostLocalWrites, HostHarnessConfig]:
    writes = _activate(home)
    executable = _agy_executable(home)
    (home / "multi-step").touch()
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        home,
        {"HOME": str(home)},
        executable,
        home,
    )
    return writes, config


def _agy_executable(home: Path) -> Path:
    fixture = Path(__file__).parents[1] / "provider/tests/host_agy_cli.py"
    executable = home / "agy"
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    return executable


def _enqueue(writes: HostLocalWrites, name: str, text: str) -> HarnessTurn:
    receipt = writes.accept(
        InboundRequest(
            AGENT, OriginPrincipal(f"agent:{OTHER_AGENT}"), OperationKey(name), "chat", text
        )
    ).receipt
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, receipt.inbox_id)
    assert fact is not None
    return HarnessTurn(receipt.inbox_operation_id, (fact,))


async def _next_terminal(
    adapter: HostHarnessAdapter,
    session: HarnessSession,
    events: AsyncIterator[ArpEvent],
) -> TurnCompleted:
    async with asyncio.timeout(8):
        async for event in events:
            _ = await adapter.observe_event(AGENT, session, event)
            if isinstance(event, TurnCompleted):
                return event
    raise AssertionError("Antigravity closed before the turn completed")


async def test_antigravity_resident_stream_reads_record_confirmed_inputs_and_reaps(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    adapter = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    first = _enqueue(writes, "one", "first user input")
    session = await adapter.open_session(AGENT, first)
    identity = adapter.session_identity(session)
    source = ExternalRecordSource("antigravity", config.provider_home, config.workspace)
    recovered = HostHarnessAdapter({AGENT: config}, writes, clock=system_clock())
    assert recovered.bound_sessions(AGENT, source) == (identity,)
    try:
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            original = read_harness_process(conn)
        assert original is not None
        events = session.events()
        for member, reply in (
            (first, "first answer"),
            (_enqueue(writes, "two", "second user input"), "second answer"),
        ):
            _ = (home / "reply-blocks.json").write_text(
                json.dumps([f"{HIDE_FROM_USER}\nprivate", f"{DISPLAY_TO_USER}\n{reply}"])
            )
            await session.deliver([await adapter.prepare_input(AGENT, session, member)])
            terminal = await _next_terminal(adapter, session, events)
            assert terminal.session_id == identity
            scan = await adapter.scan(AGENT, identity, writer_alive=True)
            [turn] = [turn for turn in scan.turns if turn.input_keys == (member.key,)]
            assert turn.status is ProjectedTurnStatus.COMPLETED
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_harness_process(conn) == original
    finally:
        await adapter.close_session(AGENT, session)
        adapter.forget_session(session)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_harness_process(conn) is None

    successor = _enqueue(writes, "three", "last user input")
    resumed = await recovered.open_session(AGENT, successor)
    try:
        assert recovered.session_identity(resumed) == identity
    finally:
        await recovered.close_session(AGENT, resumed)
        recovered.forget_session(resumed)


async def test_explicit_handoff_replaces_an_older_binding_of_the_target_harness(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes, config = _configured(home)
    clock = system_clock()
    registry = FileSessionRegistry(harness_sessions_dir(home=writes.node.host_db.parent))
    older = str(UUID(int=2))
    stamp = clock.now().isoformat()
    registry.save(SessionRecord(AGENT.int, older, str(home), "", stamp, stamp, "antigravity"))

    prior = _enqueue(writes, "previous", "previous Codex input")
    result = ProjectedTurnResult(
        harness="codex", session_id=str(UUID(int=3)), provider_turn_id="prior-turn"
    )
    handoff = ExternalHarnessHandoff(
        from_harness="codex",
        from_provider_home=home,
        inbox_id=prior.inbound.receipt.inbox_id,
        session_id=result.session_id,
        provider_turn_id="prior-turn",
        result_sha256=sha256(result.model_dump_json().encode()).hexdigest(),
    )
    settings = replace(config, external_handoff=handoff)
    first = replace(
        _enqueue(writes, "handoff", "start the successor"),
        previous=PreviousTurn(result, "prior Codex reply"),
    )

    adapter = HostHarnessAdapter({AGENT: settings}, writes, clock=clock)
    session = await adapter.open_session(AGENT, first)
    try:
        source = ExternalRecordSource("antigravity", home, home)
        identity = adapter.session_identity(session)
        assert identity != older
        assert adapter.bound_sessions(AGENT, source) == (identity,)
    finally:
        await adapter.close_session(AGENT, session)
        adapter.forget_session(session)
