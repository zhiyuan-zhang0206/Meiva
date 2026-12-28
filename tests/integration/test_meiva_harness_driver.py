"""Exercise the MMHR session adapter against real Meiva Harness child processes."""

from __future__ import annotations

import asyncio
import os
import shlex
import signal
import sys
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import aclosing, contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.messages.timestamp_policy import TimestampPolicy
from base.agents.prompt.compose import note
from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    ArpEvent,
    CompactionFailed,
    ContextCompacted,
    ContextUsage,
    InputInContext,
    InputReceived,
    ModelCallFinished,
    SessionFailed,
    SessionStarted,
    TextDelta,
    TimelineItemAdded,
    TurnCompleted,
    TurnStarted,
)
from base.api_contracts.harness.arp.jsonl import dump_event
from base.api_contracts.harness.launch import HarnessLaunchSpec, dump_launch_spec
from base.api_contracts.harness.values import NoteTag
from base.api_contracts.host.ancestor_wire import AncestorLayer
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.host.env.process_lifecycle import WORKLOAD_NICE, ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.harness.protocol import HarnessSession
from meiva.support.credentials import NO_CREDENTIALS, HostCredentials
from meiva.support.packages.skills.tests.homes import start_without_builtins
from meiva_harness.agent.runtime.meiva_harness.sqlite_checkpoint import (
    read_meiva_harness_checkpoint,
)
from meiva_harness.process import load_launch_spec
from meiva_harness.record_wire import database_path
from meiva_harness.storage.schema import MEIVA_HARNESS_DB
from meiva_harness.tests.fake_model import BEFORE_COMPACTION, COMPACTED_AWAY
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.composer.tests.recall_fixture import (
    DecisionServer,
    no_hits,
    write_skill,
)
from meiva_meta_harness.agent_host.invocation.external.meiva_harness import (
    MeivaHarnessSessions,
    clean_stale_run_files,
)
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_config import (
    MeivaHarnessConfig,
)
from meiva_meta_harness.agent_host.invocation.external.meiva_harness_session import (
    MeivaHarnessSession,
)
from meiva_meta_harness.agent_host.invocation.host_local import (
    HarnessTurn,
    HostLocalNode,
    HostLocalWrites,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.config import (
    AgentConfig,
    HostConfig,
    MeivaHarnessProfile,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.meiva_harness import (
    meiva_harness_configs,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.hosted_memory import (
    AncestorChain,
    HostedMemory,
)
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import combined_input_key
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import book_model_calls
from meiva_meta_harness.agent_host.invocation.tests.delivery_fixture import WAIT_S
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_MODEL = "claude-haiku-4-5-20251001"
_FAST = "meiva_harness.tests.fake_model:make_model"
_SLOW = "meiva_harness.tests.fake_model:make_slow_model"
_SDK_MEMBERS = "meiva_harness.tests.fake_model:make_sdk_members_model"
_SELF_COMPACTING = "meiva_harness.tests.fake_model:make_self_compacting_model"
_AUTO_COMPACTED = "meiva_harness.tests.fake_model:make_auto_compacted_model"
_BUSY = "meiva_harness.tests.fake_model:make_busy_model"
_PROBE = "meiva_harness.tests.fake_model:make_identity_probe_model"


class _Wake:
    def wake(self, agent: UUID) -> None:
        _ = agent


class _FakeSDK:
    def __init__(self, home: Path) -> None:
        self.path = home / "run" / "host-sdk.sock"
        self.registered: list[tuple[UUID, Path, int]] = []
        self.active = False

    @contextmanager
    def register_harness_process(self, agent: UUID, workspace: Path, pid: int):
        self.registered.append((agent, workspace, pid))
        self.active = True
        try:
            yield
        finally:
            self.active = False


def _clock() -> Clock:
    return Clock(ClockConfig("UTC", None), timers=SYSTEM_TIMERS)


def _host(home: Path) -> HostLocalWrites:
    _ = start_without_builtins(home)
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
    record_hosted(writes.node.host_db, AGENT)
    return writes


def _node_config(home: Path, *, thread_id: int | None = 42, enable_sdk: bool = False) -> HostConfig:
    workspace = home / "workspace"
    workspace.mkdir(exist_ok=True)
    return HostConfig(
        meiva_harness_executable=Path(sys.executable).with_name("meiva-harness"),
        node="mini",
        cluster=CLUSTER,
        agents=[
            AgentConfig(
                agent=AGENT,
                workspace=workspace,
                activate=True,
                harness=Harness.MEIVA,
                model=_MODEL,
                meiva_harness=MeivaHarnessProfile(thread_id=thread_id, delivery="prefix"),
            )
        ],
        port=1,
        enable_sdk=enable_sdk,
        credentials_file=Path("credentials"),
    )


def _config(
    home: Path,
    *,
    credentials: HostCredentials | None = None,
    llm_override: str = _FAST,
    thread_id: int | None = 42,
    enable_sdk: bool = False,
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
    config = _node_config(home, thread_id=thread_id, enable_sdk=enable_sdk)
    built = meiva_harness_configs(
        config,
        config.agents,
        homes=homes,
        environment=environment,
        credentials_uid=os.geteuid(),
        darwin=False,
    )[AGENT]
    return replace(built, llm_override=llm_override)


def _chat(writes: HostLocalWrites, text: str, delivery: object | None = None) -> int:
    from base.api_contracts.conversation.inbox_delivery import InboxDelivery

    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            InboxKind.USER,
            text,
            delivery=InboxDelivery.STEER if delivery is None else delivery,  # pyright: ignore[reportArgumentType]
        )
    ).receipt.inbox_id


def _offer(writes: HostLocalWrites, *texts: str, hosted: HostedMemory | None = None) -> HarnessTurn:
    ids = tuple(_chat(writes, text) for text in texts)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        facts = tuple(read_inbound_fact(conn, AGENT, row_id) for row_id in ids)
    assert all(fact is not None for fact in facts)
    return HarnessTurn(
        combined_input_key(AGENT, ids),
        tuple(fact for fact in facts if fact is not None),
        hosted_context=hosted,
    )


async def _wait_for[T](events: AsyncIterator[ArpEvent], kind: type[T]) -> T:
    async with asyncio.timeout(WAIT_S):
        async for event in events:
            if isinstance(event, kind):
                return event
            assert not isinstance(event, SessionFailed), event.error
    pytest.fail(f"session ended before {kind.__name__}")


async def _observed(
    factory: MeivaHarnessSessions, session: HarnessSession
) -> AsyncGenerator[ArpEvent, None]:
    """The session's events, each shown to the factory first, as the Host's driver does."""
    async with aclosing(session.events()) as events:
        async for event in events:
            await factory.observe_event(AGENT, session, event)
            yield event


async def _deliver(
    factory: MeivaHarnessSessions, session: HarnessSession, offer: HarnessTurn
) -> None:
    await session.deliver((await factory.prepare_input(AGENT, session, offer),))


async def _assert_identity(events: AsyncIterator[ArpEvent]) -> None:
    assert (await _wait_for(events, SessionStarted)).session_id == "42"


async def _assert_live_batch(
    factory: MeivaHarnessSessions,
    session: HarnessSession,
    batch: HarnessTurn,
    events: AsyncIterator[ArpEvent],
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
    recovered: MeivaHarnessSessions,
    first: HarnessTurn,
    second: HarnessTurn,
) -> None:
    observations = recovered.scan_record(AGENT, (first.key, second.key)).turns
    assert [obs.input_keys for obs in observations] == [(first.key,), (second.key,)]
    assert all(obs.status is ProjectedTurnStatus.COMPLETED for obs in observations)
    assert observations[0].result.checkpoint_id != observations[1].result.checkpoint_id
    assert observations[1].result.meiva_reply == "Meiva harness reply"
    assert observations[0].committed is not None
    assert observations[1].committed is not None
    complete = "\n".join(item.payload for item in observations[1].committed.items)
    assert "Queued member one" in complete
    assert "Queued member two" in complete


@pytest.mark.parametrize(
    ("enable_sdk", "present"),
    [
        (
            True,
            "agents,agents.spawn,files,mcps,schedules,self,self.attach,self.compact,ui,understand",
        ),
        (False, "files,mcps,understand"),
    ],
)
async def test_executed_code_sees_every_sdk_member_that_works(
    tmp_path: Path, enable_sdk: bool, present: str
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SDK_MEMBERS, enable_sdk=enable_sdk)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    offer = _offer(writes, "List your SDK")
    parent_before = os.getpriority(os.PRIO_PROCESS, 0)
    session = await factory.open_session(AGENT)
    try:
        assert isinstance(session, MeivaHarnessSession)
        assert session.cli_pid is not None
        assert os.getpriority(os.PRIO_PROCESS, session.cli_pid) == max(parent_before, WORKLOAD_NICE)
        assert os.getpriority(os.PRIO_PROCESS, 0) == parent_before
        async with aclosing(session.events()) as events:
            await _deliver(factory, session, offer)
            result = await _wait_for(events, TimelineItemAdded)
            while result.item.kind != "tool_call_output" or result.item.activity_pending:
                result = await _wait_for(events, TimelineItemAdded)
            assert f"SDK:{present}\n" in result.item.payload
            _ = await _wait_for(events, TurnCompleted)
    finally:
        await session.close()


# meiva:note
# A real session over its checkpoint file. The context is compacted in the second turn's first step,
# by the Agent or by the harness. The Host then gives the new window its standing context inside the
# same turn, so the next model call reads the standing head, the summary (with the note naming the
# history dump) and MMHR's note, and nothing of the old history: not the step that compacted, its call
# or its result. The next turn adds only what came after.
@pytest.mark.parametrize("model", [_SELF_COMPACTING, _AUTO_COMPACTED])
async def test_a_compacted_agent_goes_on_from_its_summary(tmp_path: Path, model: str) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=model, enable_sdk=True)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    compacted = "system,system_note,compact_summary,system_note"
    window = "summary=True old=False standing=True"
    turns = (
        (_offer(writes, COMPACTED_AWAY), BEFORE_COMPACTION),
        (_offer(writes, "Work"), f"{compacted} {window}"),
        (_offer(writes, "Go on"), f"{compacted},ai,inbound {window}"),
    )
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(_observed(factory, session)) as events:
            for offer, reply in turns:
                await _deliver(factory, session, offer)
                turn = await _wait_for(events, TurnCompleted)
                assert turn.text == reply
                assert turn.committed is not None
                assert [item.input_key for item in turn.committed.inputs] == [offer.key]
    finally:
        await session.close()


# meiva:note
# What MMHR says in front of an input reaches Meiva Harness through the same service as every other
# harness: standing context, then the handoff, then Recall's note. Neither a later input nor a new
# process repeats what the window already holds.
async def test_a_meiva_window_is_told_everything_once(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    write_skill(home, "review")
    writes, clock = _host(home), _clock()
    keys = {"ANTHROPIC_API_KEY": "test-model-key", "GEMINI_API_KEY": "fixture-key"}
    config = _config(home, credentials=HostCredentials(keys))
    decisions = DecisionServer(lambda question: 0.95 if "skills.review`" in question else 0.01)
    context = input_context(writes, clock, decisions.transport)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=clock, input_context=context
    )
    letter = note(
        "A predecessor's letter",
        NoteTag.HARNESS_SWITCH,
        now=clock.now(),
        inputs=TimestampPolicy.off(),
    )
    parts = ("Conversation timezone", letter.text, "meiva.skills.review")

    async def told(offer: HarnessTurn) -> list[int]:
        session = await factory.open_session(AGENT)
        try:
            async with aclosing(_observed(factory, session)) as events:
                await _deliver(factory, session, offer)
                turn = await _wait_for(events, TurnCompleted)
        finally:
            await session.close()
        assert turn.committed is not None
        text = "\n".join(item.payload for item in turn.committed.items)
        return [text.find(part) for part in parts]

    first = await told(replace(_offer(writes, "Review change 1"), opening_notes=(letter,)))
    assert first == sorted(first) and first[0] >= 0
    assert await told(_offer(writes, "Review change 2")) == [-1, -1, -1]


async def test_resident_child_keeps_sdk_scope_and_projects_successive_batches(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    factory_writes = _host(home)
    config = _config(home)
    sdk = _FakeSDK(home)
    factory = MeivaHarnessSessions(
        lambda _agent: config,
        factory_writes,
        clock=_clock(),
        input_context=input_context(factory_writes, _clock()),
        sdk=sdk,
    )
    first = replace(
        _offer(factory_writes, "First message"),
        opening_notes=(
            note(
                "A predecessor's letter",
                NoteTag.HARNESS_SWITCH,
                now=_clock().now(),
                inputs=TimestampPolicy.off(),
            ),
        ),
    )
    second = _offer(factory_writes, "Queued member one", "Queued member two")
    session = await factory.open_session(AGENT)
    assert sdk.active and len(sdk.registered) == 1
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            for batch in (first, second):
                await _assert_live_batch(factory, session, batch, events)

        recovered = MeivaHarnessSessions(
            lambda _agent: config,
            factory_writes,
            clock=_clock(),
            input_context=input_context(factory_writes, _clock()),
        )
        _assert_sealed_batches(recovered, first, second)
        assert sdk.active and len(sdk.registered) == 1
    finally:
        await session.close()
    assert not sdk.active
    _, _, pid = sdk.registered[0]
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert not list((home / "run" / "meiva_harness").glob("*"))


async def test_targeted_interrupt_and_stale_steer_leave_next_turn_eligible(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_SLOW)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    first = _offer(writes, "Stop this turn")
    queued = _offer(writes, "This turn stays eligible")
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, first)
            start = await _wait_for(events, TurnStarted)
            ready = await factory.prepare_input(AGENT, session, queued)
            assert not await session.steer(SteerCommand(ready, "stale", start.generation))
            await session.interrupt(turn_id=start.turn_id)
            done = await _wait_for(events, TurnCompleted)
            assert done.interrupted and done.turn_id == start.turn_id
        observations = factory.scan_record(AGENT, (first.key, queued.key)).turns
        assert [obs.input_keys for obs in observations] == [(first.key,)]
        assert observations[0].status is ProjectedTurnStatus.INTERRUPTED
    finally:
        await session.close()


def _booked(writes: HostLocalWrites) -> list[tuple[str, int, int, int]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return conn.execute(
            "SELECT call_id, turn_inbox_id, tokens_in, tokens_out FROM host_llm_usage_ledger"
        ).fetchall()


# meiva:note
# The call's tool is still running when the turn is cut, so no checkpoint of a finished turn ever
# names the call. The live event and the harness's journal both carry it, under one id.
@pytest.mark.parametrize("killed", [False, True], ids=["interrupted", "killed"])
async def test_a_call_of_a_turn_cut_short_is_booked_once(tmp_path: Path, killed: bool) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, llm_override=_BUSY)
    sdk = _FakeSDK(home)
    factory = MeivaHarnessSessions(
        lambda _agent: config,
        writes,
        clock=_clock(),
        input_context=input_context(writes, _clock()),
        sdk=sdk,
    )
    offer = _offer(writes, "Work until stopped")
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _deliver(factory, session, offer)
            start = await _wait_for(events, TurnStarted)
            live = (await _wait_for(events, ModelCallFinished)).call
            if killed:
                ((_, _, pid),) = sdk.registered
                os.kill(pid, signal.SIGKILL)
            else:
                await session.interrupt(turn_id=start.turn_id)
                assert (await _wait_for(events, TurnCompleted)).interrupted
    finally:
        await session.close()

    reread = factory.scan_record(AGENT, (offer.key,)).calls
    assert reread == (live,)
    for calls in ((live,), reread):
        book_model_calls(writes, AGENT, calls)
    assert _booked(writes) == [(live.call_id, offer.members[0].receipt.inbox_id, 1, 1)]


@pytest.mark.parametrize(
    ("recorded", "thread"),
    [(None, str(AGENT)), (42, "42")],
    ids=["uuid-thread", "recorded-number-thread"],
)
async def test_a_restarted_agent_without_an_alias_resumes_its_thread(
    tmp_path: Path, recorded: int | None, thread: str
) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, thread_id=recorded, llm_override=_PROBE, enable_sdk=True)
    assert config.thread_id == thread
    offers: list[HarnessTurn] = []
    for text in ("Before the restart", "After the restart"):
        factory = MeivaHarnessSessions(
            lambda _agent: config,
            writes,
            clock=_clock(),
            input_context=input_context(writes, _clock()),
        )
        offers.append(_offer(writes, text))
        session = await factory.open_session(AGENT)
        try:
            async with aclosing(session.events()) as events:
                started = await _wait_for(events, SessionStarted)
                assert started.session_id == thread
                assert started.cwd == str(config.workspace)
                assert started.resumed == (len(offers) > 1)
                await _deliver(factory, session, offers[-1])
                _ = await _wait_for(events, TurnCompleted)
        finally:
            await session.close()
    scan = factory.scan_record(AGENT, tuple(offer.key for offer in offers))
    assert [observation.input_keys for observation in scan.turns] == [(o.key,) for o in offers]
    with MEIVA_HARNESS_DB.read(database_path(config.meiva_home, AGENT), timeout_s=2) as conn:
        history = read_meiva_harness_checkpoint(conn, thread_id=thread)
    assert history is not None
    shown = str(history)
    assert "Before the restart" in shown and "After the restart" in shown
    probe = config.workspace / "memory" / "probe.md"
    assert f"{AGENT} None {AGENT} | {probe}" in shown


def test_scan_record_rejects_wrong_harness_schema_version(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    database = tmp_path / "harness/state/agents" / str(AGENT) / "meiva_harness.db"
    database.parent.mkdir(parents=True)
    replace(MEIVA_HARNESS_DB, version=2).ensure(database, darwin=False, timeout_s=1)
    before = database.stat()

    scan = factory.scan_record(AGENT, ("a" * 64,))
    assert not scan.turns
    assert len(scan.gaps) == 1 and "SchemaVersionError" in scan.gaps[0].detail

    after = database.stat()
    assert (after.st_ino, after.st_size, after.st_mtime_ns) == (
        before.st_ino,
        before.st_size,
        before.st_mtime_ns,
    )


# meiva:note
# The Host offers a message queued during a compact command once the command is done. The message is a
# turn of its own, with the standing context in front of it once and no reply of the model between.
async def test_a_message_queued_behind_a_compact_command_is_answered(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(_observed(factory, session)) as events:
            await _deliver(factory, session, _offer(writes, "Before"))
            _ = await _wait_for(events, TurnCompleted)
            async with asyncio.TaskGroup() as tasks:
                _ = tasks.create_task(session.compact())
                queued = _offer(writes, "Queued behind the command")
                _ = tasks.create_task(_wait_for(events, ContextCompacted))
            await _deliver(factory, session, queued)
            turn = await _wait_for(events, TurnCompleted)
    finally:
        await session.close()
    assert turn.committed is not None
    assert [item.input_key for item in turn.committed.inputs] == [queued.key]
    items = turn.committed.items
    assert items[3].payload.startswith("Standing context from Meiva Multi-Harness Runtime (MMHR):")
    assert [item.source or item.kind for item in items] == [
        *("exec_timeout", "compact_request", "history_dump", "context"),
        *("user", "assistant_message"),
    ]


async def test_a_compact_command_before_any_message_changes_nothing(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes, config = _host(home), _config(home)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    session = await factory.open_session(AGENT)
    chat = _offer(writes, "First chat after compact")
    try:
        async with aclosing(_observed(factory, session)) as events:
            async with asyncio.TaskGroup() as tasks:
                refused = tasks.create_task(_refusal(session))
                _ = await _wait_for(events, CompactionFailed)
            assert refused.result() == "There is no conversation to compact yet."
            entry = await factory.prepare_input(AGENT, session, chat)
            assert "Conversation timezone" in entry.text
            assert "compacted its context" not in entry.text
            await session.deliver((entry,))
            assert (await _wait_for(events, TurnCompleted)).turn_id == chat.key
        assert len(factory.scan_record(AGENT, (chat.key,)).turns) == 1
    finally:
        await session.close()


async def _refusal(session: HarnessSession) -> str:
    with pytest.raises(RuntimeError) as raised:
        await session.compact()
    return str(raised.value)


async def test_missing_model_key_reports_session_failure_before_acceptance(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    writes = _host(home)
    config = _config(home, credentials=NO_CREDENTIALS)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    batch = _offer(writes, "Still pending")
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, batch)
            error = await _wait_for(events, SessionFailed)
            assert error.error == f"missing model credential ANTHROPIC_API_KEY for {_MODEL}"
        assert not database_path(config.meiva_home, config.agent).exists()
        assert factory.scan_record(AGENT, (batch.key,)).turns == ()
    finally:
        await session.close()


async def test_malformed_harness_frame_fails_the_session(tmp_path: Path) -> None:
    home = tmp_path.resolve()
    script = home / "bad-harness"
    readiness = dump_event(SessionStarted("42", _MODEL, str(home), resumed=False)).decode()
    _ = script.write_text(
        f"#!/bin/sh\nprintf %s {shlex.quote(readiness)}\nprintf 'not-json\\n'\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    writes = _host(home)
    config = replace(_config(home), executable=script)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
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

    async def ancestors() -> AncestorChain:
        return AncestorChain(
            (
                AncestorLayer(
                    uuid=UUID("01900000-0000-7000-8000-000000000009"),
                    alias=None,
                    label="Parent",
                    host="mini",
                    inherit_path=str(ancestor_workspace / "memory" / "INHERIT.md"),
                    inherit_body="ancestor inheritance fixture",
                ),
            )
        )

    standing = HostedMemory("mini", home / "shared-memory", ancestors, no_hits)
    batch = _offer(writes, "Hello with standing context", hosted=standing)
    factory = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=_clock(), input_context=input_context(writes, _clock())
    )
    session = await factory.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            await _deliver(factory, session, batch)
            _ = await _wait_for(events, TurnCompleted)
        (observation,) = factory.scan_record(AGENT, (batch.key,)).turns
        assert observation.committed is not None
        assert any(
            "ancestor inheritance fixture" in item.payload for item in observation.committed.items
        )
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

    assert config.settings.credentials_file == home.resolve() / "credentials"
    assert config.settings.credentials_uid == os.geteuid()
    dumped = config.launch_spec(host_sdk_socket=None).model_dump_json()
    assert "credentials-key" not in dumped
    assert "gemini-fixture" not in dumped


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


async def test_autonomous_commit_crosses_the_real_session_parser(tmp_path: Path) -> None:
    from base.api_contracts.harness.arp.events import TurnOrigin, Usage
    from base.api_contracts.harness.arp.jsonl import (
        CommittedTurn,
        TurnRef,
    )
    from meiva_meta_harness.agent_host.invocation.projected_turn import observe_meiva_turn

    home = tmp_path.resolve()
    executable = home / "mh-autonomous-fixture"
    clock = _clock()
    committed = CommittedTurn(
        ref=TurnRef(session_id="42", turn_id="1", checkpoint_id="checkpoint"),
        status="completed",
        started_at=None,
        ended_at=clock.now(),
        inputs=(),
        reply="Autonomous reply",
        items=(),
        context=None,
    )
    frames = (
        SessionStarted("42", None, str(home), resumed=False),
        TurnStarted("native-turn", TurnOrigin.HARNESS, (), 1),
        TurnCompleted(
            "native-turn",
            "42",
            "Autonomous reply",
            "completed",
            False,
            False,
            None,
            1,
            0,
            Usage(),
            None,
            None,
            (),
            generation=1,
            committed=committed,
        ),
    )
    output = b"".join(map(dump_event, frames)).decode()
    _ = executable.write_text(f"#!/bin/sh\nprintf %s {shlex.quote(output)}\n", encoding="utf-8")
    executable.chmod(0o700)
    writes = _host(home)
    config = replace(_config(home), executable=executable)
    driver = MeivaHarnessSessions(
        lambda _agent: config, writes, clock=clock, input_context=input_context(writes, clock)
    )
    session = await driver.open_session(AGENT)
    try:
        async with aclosing(session.events()) as events:
            await _assert_identity(events)
            started = await _wait_for(events, TurnStarted)
            ended = await _wait_for(events, TurnCompleted)
        assert started.origin is TurnOrigin.HARNESS and started.keys == ()
        assert ended == frames[-1]
        observation = observe_meiva_turn(committed)
        assert observation.origin == "harness" and observation.input_keys == ()
    finally:
        await session.close()
