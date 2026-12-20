"""Exercise the MMH session adapter against real Meiva Harness child processes."""

from __future__ import annotations

import asyncio
import os
import re
import sys
from collections.abc import AsyncIterator
from contextlib import aclosing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from langchain_core.messages import HumanMessage

from base.agents.context import HostedContext
from base.agents.context.extensions import EMPTY
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.inbox.sqlite_store import read_inbound_fact
from base.agents.incarnation.host_capability_wire import BornAncestor
from base.api_contracts.agent_contract import Harness
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.clock.tests.seeded_rng import seeded_rng
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER
from base.cluster.authority.tests.hosting_fixture import record_local
from base.db.sqlite.schema import SchemaVersionError
from base.db.sqlite.schemas.meiva_harness import MEIVA_HARNESS_DB
from base.host.credentials import NO_CREDENTIALS, HostCredentials
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.harness.events import (
    BridgeEvent,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputReceived,
    SessionBound,
    SessionFailed,
    SessionStarted,
    TextDelta,
    TurnCompleted,
    TurnStarted,
)
from base.lm.harness.protocol import HarnessSession
from services.agent_runner.agent_host.invocation.external.meiva_harness import (
    MeivaHarnessSessions,
    clean_stale_run_files,
)
from services.agent_runner.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from services.agent_runner.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from services.agent_runner.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from services.agent_runner.agent_host.invocation.host_runtime.serve.meiva_harness import (
    meiva_harness_configs,
)
from services.agent_runner.agent_host.invocation.projected_turn import ProjectedTurnStatus
from services.agent_runner.agent_host.invocation.settlement.delivery_store import combined_input_key
from services.meiva_harness.launch_spec import HarnessLaunchSpec, dump_launch_spec, load_launch_spec

_MODEL = "claude-haiku-4-5-20251001"
_FAST = "services.meiva_harness.tests.fake_model:make_model"
_SLOW = "services.meiva_harness.tests.fake_model:make_slow_model"


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


class _FakeSDK:
    def __init__(self, home: Path) -> None:
        self.path = home / "run" / "host-sdk.sock"
        self.registered: list[tuple[UUID, Path, int, tuple[str, ...]]] = []
        self.active = False

    @contextmanager
    def register_harness_process(
        self, agent: UUID, workspace: Path, pid: int, *, disabled: tuple[str, ...]
    ):
        self.registered.append((agent, workspace, pid, disabled))
        self.active = True
        try:
            yield
        finally:
            self.active = False


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)


def _host(home: Path) -> HostLocalWrites:
    agents = home / "state" / "agents"
    (agents / str(AGENT)).mkdir(parents=True)
    (home / "run").mkdir(exist_ok=True)
    node = HostLocalNode(
        agents,
        home / "state" / "host.db",
        CLUSTER,
        frozenset({"mini", "air"}),
        "mini",
        False,
        2,
        Lock(),
    )
    writes = HostLocalWrites(node, lambda _origin, target: target == AGENT, _Wake())
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _node_config(home: Path) -> HostConfig:
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    return HostConfig(
        node="mini",
        cluster=CLUSTER,
        agents=[
            AgentConfig(
                agent=AGENT,
                host_node="mini",
                workspace=workspace,
                activate=True,
                harness=Harness.MEIVA,
                model=_MODEL,
                meiva_harness=MeivaHarnessProfile(thread_id=42, delivery="prefix"),
            )
        ],
        port=1,
        local_token_file=home / "not-used",
        credentials_file=Path("credentials"),
    )


def _config(
    home: Path,
    *,
    credentials: HostCredentials | None = None,
    llm_override: str = _FAST,
) -> MeivaHarnessConfig:
    homes = ProcessHomes(home.resolve(), home.resolve(), home.resolve())
    environment = process_environment(
        ProcessKind.MEIVA_HARNESS,
        environ={
            "PATH": os.environ.get("PATH", os.defpath),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),  # noqa: S108
        },
        homes=homes,
        launch_facts={"MEIVA_MACHINE_NAME": "mini", "TZ": "UTC"},
    )
    values = (
        HostCredentials({"ANTHROPIC_API_KEY": "test-model-key"})
        if credentials is None
        else credentials
    )
    credentials_file = home / "credentials"
    _ = credentials_file.write_text(
        "".join(f"{name}={value}\n" for name, value in sorted(values.secrets.items())),
        encoding="utf-8",
    )
    credentials_file.chmod(0o600)
    built = meiva_harness_configs(
        _node_config(home),
        homes=homes,
        executable=sys.executable,
        environment=environment,
        rng=seeded_rng(),
        credentials=values,
        credentials_uid=os.geteuid(),
        darwin=False,
    )[AGENT]
    return replace(built, llm_override=llm_override)


def _chat(writes: HostLocalWrites, text: str, delivery: object | None = None) -> int:
    from base.api_contracts.inbox_delivery import InboxDelivery

    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            "chat",
            text,
            delivery=InboxDelivery.STEER if delivery is None else delivery,  # pyright: ignore[reportArgumentType]
        )
    ).receipt.inbox_id


def _offer(
    writes: HostLocalWrites, *texts: str, hosted: HostedContext | None = None
) -> HarnessTurn:
    ids = tuple(_chat(writes, text) for text in texts)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = tuple(read_inbound_fact(conn, AGENT, row_id) for row_id in ids)
    assert all(fact is not None for fact in facts)
    return HarnessTurn(
        combined_input_key(ids),
        tuple(fact for fact in facts if fact is not None),
        hosted_context=hosted,
    )


async def _wait_for[T](events: AsyncIterator[BridgeEvent], kind: type[T]) -> T:
    async with asyncio.timeout(12):
        async for event in events:
            if isinstance(event, kind):
                return event
            assert not isinstance(event, SessionFailed), event.error
    pytest.fail(f"session ended before {kind.__name__}")


async def _deliver(
    factory: MeivaHarnessSessions, session: HarnessSession, offer: HarnessTurn
) -> None:
    await session.deliver((await factory.prepare_input(AGENT, session, offer),))


async def _assert_identity(events: AsyncIterator[BridgeEvent]) -> None:
    assert (await _wait_for(events, SessionStarted)).session_id == "42"
    assert (await _wait_for(events, SessionBound)).session_id == "42"


async def _assert_live_batch(
    factory: MeivaHarnessSessions,
    session: HarnessSession,
    batch: HarnessTurn,
    events: AsyncIterator[BridgeEvent],
) -> None:
    await _deliver(factory, session, batch)
    assert (await _wait_for(events, InputReceived)).key == batch.key
    start = await _wait_for(events, TurnStarted)
    assert start.keys == (batch.key,)
    assert (await _wait_for(events, InputInContext)).turn_id == start.turn_id
    draft = await _wait_for(events, TextDelta)
    assert draft.turn_id == start.turn_id and draft.text
    usage = await _wait_for(events, ContextUsage)
    assert usage.used_tokens > 0 and usage.turn_id == start.turn_id
    result = await _wait_for(events, TurnCompleted)
    assert result.turn_id == start.turn_id and not result.interrupted


def _assert_sealed_batches(
    factory: MeivaHarnessSessions,
    recovered: MeivaHarnessSessions,
    first: HarnessTurn,
    second: HarnessTurn,
) -> None:
    observations = recovered.scan_record(AGENT, (first.key, second.key)).turns
    assert [obs.input_keys for obs in observations] == [(first.key,), (second.key,)]
    assert all(obs.status is ProjectedTurnStatus.COMPLETED for obs in observations)
    assert observations[0].result.checkpoint_id != observations[1].result.checkpoint_id
    assert (
        factory.read_reply(AGENT, observations[1].result, second.inbound.receipt.inbox_id)
        == "Meiva harness reply"
    )
    messages = factory.read_turn_messages(
        AGENT, observations[1].result, second.inbound.receipt.inbox_id
    )
    complete = "\n".join(str(message.content) for message in messages)
    stamp = r"\[\d{4}-\d{2}-\d{2} [A-Z][a-z]{2} \d{2}:\d{2}:\d{2}\]"
    assert re.search(stamp + r"\n\nQueued member one", complete)
    assert re.search(stamp + r"\n\nQueued member two", complete)
    first_messages = factory.read_turn_messages(
        AGENT, observations[0].result, first.inbound.receipt.inbox_id
    )
    assert any("A predecessor's letter" in str(m.content) for m in first_messages)


async def test_resident_child_keeps_sdk_scope_and_projects_successive_batches(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    factory_writes = _host(home)
    config = _config(home)
    sdk = _FakeSDK(home)
    factory = MeivaHarnessSessions(lambda _agent: config, factory_writes, clock=_clock(), sdk=sdk)
    first = replace(
        _offer(factory_writes, "First message"),
        opening_notes=(HumanMessage(content="A predecessor's letter"),),
    )
    second = _offer(factory_writes, "Queued member one", "Queued member two")
    session = await factory.open_session(AGENT, first)
    assert sdk.active and len(sdk.registered) == 1
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            for batch in (first, second):
                await _assert_live_batch(factory, session, batch, events)

        recovered = MeivaHarnessSessions(lambda _agent: config, factory_writes, clock=_clock())
        _assert_sealed_batches(factory, recovered, first, second)
        assert sdk.active and len(sdk.registered) == 1
    finally:
        await session.close()
    assert not sdk.active
    _, _, pid, _ = sdk.registered[0]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not list((home / "run" / "meiva_harness").glob("*"))


async def test_targeted_interrupt_and_stale_steer_leave_next_turn_eligible(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SLOW)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    first = _offer(writes, "Stop this turn")
    queued = _offer(writes, "This turn stays eligible")
    session = await factory.open_session(AGENT, first)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, first)
            start = await _wait_for(events, TurnStarted)
            ready = await factory.prepare_input(AGENT, session, queued)
            assert not await session.steer(ready, "stale", start.generation)
            await session.interrupt(turn_id=start.turn_id)
            done = await _wait_for(events, TurnCompleted)
            assert done.interrupted and done.turn_id == start.turn_id
        observations = factory.scan_record(AGENT, (first.key, queued.key)).turns
        assert [obs.input_keys for obs in observations] == [(first.key,)]
        assert observations[0].status is ProjectedTurnStatus.INTERRUPTED
    finally:
        await session.close()


def test_scan_record_rejects_wrong_harness_schema_version(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    replace(MEIVA_HARNESS_DB, version=2).ensure(config.database, darwin=False, timeout_s=1)
    before = config.database.read_bytes()

    with pytest.raises(SchemaVersionError, match="SQLite schema version 2, expected 1"):
        _ = factory.scan_record(AGENT, ("a" * 64,))

    assert config.database.read_bytes() == before


async def test_compact_can_open_a_session_before_any_chat(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            async with asyncio.TaskGroup() as tasks:
                _ = tasks.create_task(session.compact())
                _ = tasks.create_task(_wait_for(events, ContextCompacted))
            chat = _offer(writes, "First chat after compact")
            await _deliver(factory, session, chat)
            assert (await _wait_for(events, TurnCompleted)).turn_id == chat.key
        assert len(factory.scan_record(AGENT, (chat.key,)).turns) == 1
    finally:
        await session.close()


async def test_missing_model_key_reports_session_failure_before_acceptance(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, credentials=NO_CREDENTIALS)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    batch = _offer(writes, "Still pending")
    session = await factory.open_session(AGENT, batch)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, batch)
            error = await _wait_for(events, SessionFailed)
            assert error.error == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
        assert not config.database.exists()
        assert factory.scan_record(AGENT, (batch.key,)).turns == ()
    finally:
        await session.close()


async def test_malformed_harness_frame_fails_the_session(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    script = home / "bad-harness"
    _ = script.write_text(
        """#!/bin/sh
printf '%s\\n' '{"type":"ready","thread_id":42}' 'not-json'
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    writes = _host(home)
    config = replace(_config(home), executable=script)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            error = await _wait_for(events, SessionFailed)
            assert error.error.startswith("Meiva Harness emitted an invalid frame:")
            assert len(error.error) < 4096
    finally:
        await session.close()


async def test_hosted_context_with_ancestors_remains_in_checkpoint(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    ancestor_workspace = home / "ancestor"
    (ancestor_workspace / "memory").mkdir(parents=True)
    _ = (ancestor_workspace / "memory" / "INHERIT.md").write_text(
        "ancestor inheritance fixture", encoding="utf-8"
    )
    writes = _host(home)
    config = _config(home)
    standing = HostedContext(
        config.workspace,
        "mini",
        home / "shared-memory",
        lambda: (
            (BornAncestor(agent_id=9, label="Parent", host="mini", depth=1), ancestor_workspace),
        ),
        EMPTY,
    )
    batch = _offer(writes, "Hello with standing context", hosted=standing)
    factory = MeivaHarnessSessions(lambda _agent: config, writes, clock=_clock())
    session = await factory.open_session(AGENT, batch)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, batch)
            _ = await _wait_for(events, TurnCompleted)
        (observation,) = factory.scan_record(AGENT, (batch.key,)).turns
        messages = factory.read_turn_messages(
            AGENT, observation.result, batch.inbound.receipt.inbox_id
        )
        assert any("ancestor inheritance fixture" in str(m.content) for m in messages)
    finally:
        await session.close()


def test_the_host_built_launch_spec_round_trips_through_the_harness_loader(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    home.mkdir(exist_ok=True)
    config = _config(home)
    socket = home / "run" / "host-sdk.sock"
    spec = config.launch_spec(host_sdk_socket=socket)
    path = home / "spec.json"
    path.write_bytes(dump_launch_spec(spec))
    loaded = load_launch_spec(path)
    assert loaded == spec
    assert loaded.host_sdk_socket == socket
    assert "MEIVA_HOST_SDK_SOCKET" not in loaded.environment
    assert set(spec.model_dump()) == set(HarnessLaunchSpec.model_fields)


def test_meiva_harness_uses_host_credentials_not_a_home_dotenv(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    home.mkdir(exist_ok=True)
    _ = (home / ".env").write_text("ANTHROPIC_API_KEY=dotenv-key\n", encoding="utf-8")

    config = _config(
        home,
        credentials=HostCredentials(
            {
                "ANTHROPIC_API_KEY": "credentials-key",
                "ANTHROPIC_WORKSPACE_ID": "ws-fixture",
                "ANTHROPIC_CUSTOM_HEADERS": "x-fixture: enabled",
                "GEMINI_API_KEY": "gemini-fixture",
                "BRAVE_API_KEY": "brave-fixture",
            }
        ),
    )

    assert config.credentials_file == home.resolve() / "credentials"
    assert config.credentials_uid == os.geteuid()
    assert config.model_unavailable_reason is None
    dumped = config.launch_spec(host_sdk_socket=None).model_dump_json()
    assert "credentials-key" not in dumped
    assert "gemini-fixture" not in dumped
    ignored = _config(home, credentials=NO_CREDENTIALS)
    assert (
        ignored.model_unavailable_reason
        == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
    )


def test_runtime_cleanup_removes_stale_spec_and_key_files(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    run_dir = home / "run" / "meiva_harness"
    run_dir.mkdir(parents=True)
    stale = run_dir / "old.json"
    stale_key = run_dir / "old.key"
    leftover_dir = run_dir / "nested"
    leftover_dir.mkdir()
    _ = stale.write_text("{}", encoding="utf-8")
    _ = stale_key.write_text("secret", encoding="utf-8")

    removed = clean_stale_run_files(home)

    assert set(removed) == {stale, stale_key}
    assert not stale.exists() and not stale_key.exists()
    assert leftover_dir.is_dir()
