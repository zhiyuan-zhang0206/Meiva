"""Delivery through the real Antigravity adapter, and delivery's own ordering and settlement rules."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, nullcontext
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline.timeline_v4 import (
    TimelineItemKind,
    TimelineItemStatus,
    TimelineItemV4,
)
from base.api_contracts.harness.arp.commands import SteerCommand
from base.api_contracts.harness.arp.events import (
    TurnFaulted,
    TurnOrigin,
    TurnStarted,
)
from base.api_contracts.harness.arp.jsonl import (
    CommittedInput,
    CommittedTurn,
    TurnRef,
    input_uuid,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity.transcript.input_store import LEDGER_NAME, load_ledger
from base.lm.harness.delivery import HarnessInput
from mmhr.agent_host.invocation.composer.tests.input_contexts import input_context
from mmhr.agent_host.invocation.external.host_harness import HostHarnessAdapter
from mmhr.agent_host.invocation.external.resident_policy import ResidentPolicy
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.serve.delivery_loop.startup import (
    record_observations,
)
from mmhr.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from mmhr.agent_host.invocation.host_runtime.tests.managed.stop_fixture import undecided
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedHarness,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
    observe_faulted_turn,
    observe_meiva_turn,
)
from mmhr.agent_host.invocation.provider.sdk_tools import HostToolLaunch
from mmhr.agent_host.invocation.provider.session_config import HostHarnessConfig
from mmhr.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    NO_EVIDENCE,
    RecordProfile,
    write_projection,
)
from mmhr.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
    resolve_members,
)
from mmhr.agent_host.invocation.settlement.projection_store import (
    read_inbox_operation_ids,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from mmhr.agent_host.invocation.tests.delivery_fixture import (
    WAIT_S,
    GapDriver,
    GapSession,
    OrderDriver,
    accept,
    delivery_writes,
    wait_for,
    wait_turn,
)
from mmhr.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from mmhr.domain.inbox.sqlite_store import read_inbound_facts
from mmhr.domain.peer_contract.tests.ids import AGENT
from mmhr.domain.timeline.v4_store import TimelineItemWrite, TimelineStoreV4
from mmhr.storage.schemas.agent import AGENT_DB

_AGY_CLI = Path(__file__).parents[2] / "provider" / "tests" / "host_agy_cli.py"


async def test_antigravity_delivery_batches_pending_rows(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
        tools=HostToolLaunch(
            root / "sdk.sock", Path(sys.executable), UUID(int=1), lambda _: nullcontext()
        ),
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    driver, runtime = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    first = accept(writes, "first agy input", InboxDelivery.QUEUE)
    second = accept(writes, "second agy input", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        first_turn = await wait_turn(writes, first)
        second_turn = await wait_turn(writes, second)
        assert first_turn.turn_key == second_turn.turn_key
        assert first_turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, first_turn.turn_key) == (
                first,
                second,
            )
            assert list(read_delivery_batches(conn).values()) == [(first, second)]
        reply = await runtime.projection.read_latest_reply(AGENT)
        assert reply is not None
        order = ("Standing context from", "SDK guidance", "first agy input", "second agy input")
        assert sorted(order, key=reply.index) == list(order)
        assert len((root / "launches").read_text(encoding="utf-8").splitlines()) == 1
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_a_failed_turn_shows_its_reason_and_does_not_run_again(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    _ = (root / "prompt-error").write_text(
        "quota used up until 5 pm for key sk-ab12***wxyz.", encoding="utf-8"
    )
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    driver, _ = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )
    inbox_id = accept(writes, "hello", InboxDelivery.QUEUE)
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        turn = await wait_turn(writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.FAILED
        for _ in range(5):
            wake.set()
            await asyncio.sleep(0.1)
        assert (root / "prompts").read_text(encoding="utf-8") == "prompt\n"
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        rows = [
            (item.source, item.payload)
            for item in TimelineStoreV4().read_page(conn).items
            if item.kind is TimelineItemKind.SYSTEM_NOTE
        ]
        assert [
            fact.receipt.inbox_id for fact in read_inbound_facts(conn, AGENT, after_id=0, limit=9)
        ] == [inbox_id]
    [(source, payload)] = rows
    assert source == "status:failed"
    assert payload == "turn failed: Antigravity: quota used up until 5 pm for key ***"


@asynccontextmanager
async def _running(
    root: Path,
    *,
    policy: ResidentPolicy | None = None,
) -> AsyncGenerator[tuple[HostLocalWrites, DeliveryService]]:
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    delivery = DeliveryService(
        writes,
        clock,
        external_driver(writes, clock, adapter, config)[0],
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        policy=policy or ResidentPolicy(),
    )
    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        yield writes, delivery
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


_ERROR = "EXHAUSTED (code 429): Quota reached. Resets in 3h."


def _notes(writes: HostLocalWrites) -> list[tuple[str | None, object]]:
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        return [
            (item.source, item.payload)
            for item in TimelineStoreV4().read_page(conn).items
            if item.kind is TimelineItemKind.SYSTEM_NOTE
        ]


async def test_unverified_agy_work_holds_resident_without_a_lost_task_notice(
    tmp_path: Path,
) -> None:
    # The fixture has no Connect task inventory. A zero idle TTL exercises
    # the real reap check without waiting for a timer.
    async with _running(tmp_path, policy=ResidentPolicy(idle_ttl_seconds=0)) as (writes, delivery):
        result = await wait_turn(writes, accept(writes, "hello", InboxDelivery.QUEUE))
        assert result.status is ProjectedTurnStatus.COMPLETED
        state = delivery._agents[AGENT]
        await wait_for(lambda: not state.busy, "the delivery lane stayed busy")
        resident = state.session
        assert resident is not None
        assert resident.background_work().unverified
        await delivery._retire_expired_session(AGENT, state)
        assert state.session is resident
        await delivery.quiesce(AGENT)
        assert state.session is None
    assert _notes(writes) == []


@pytest.mark.parametrize("earlier_reply", [False, True])
async def test_an_error_outside_the_record_fails_only_its_own_turn(
    tmp_path: Path, earlier_reply: bool
) -> None:
    root = tmp_path.resolve()
    error = root / "provider-error"
    async with _running(root) as (writes, _):
        if earlier_reply:
            _ = await wait_turn(writes, accept(writes, "warm up", InboxDelivery.QUEUE))
        _ = error.write_text(_ERROR, encoding="utf-8")
        refused = await wait_turn(writes, accept(writes, "refused", InboxDelivery.QUEUE))
        error.unlink()
        answered = await wait_turn(writes, accept(writes, "after the reset", InboxDelivery.QUEUE))
    assert refused.status is ProjectedTurnStatus.FAILED
    assert answered.status is ProjectedTurnStatus.COMPLETED
    assert answered.turn_key != refused.turn_key
    assert _notes(writes) == [("status:failed", f"turn failed: {_ERROR}")]


@pytest.mark.parametrize("harness", ["claude_code", "meiva"])
async def test_a_failed_input_stays_with_its_turn_when_the_record_folds_it_into_the_next(
    tmp_path: Path, harness: ProjectedHarness
) -> None:
    writes = delivery_writes(tmp_path.resolve(), asyncio.Event())
    failed = accept(writes, "failed", InboxDelivery.QUEUE)
    answered = accept(writes, "answered", InboxDelivery.QUEUE)
    now = datetime(2026, 12, 16, tzinfo=UTC)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        operations = {inbox: key for key, inbox in read_inbox_operation_ids(conn).items()}
        keys = (operations[failed], operations[answered])
        fault = observe_faulted_turn(harness, "session", "turn-1", keys[:1], "Quota reached.", now)
        _ = write_projection(conn, fault, NO_EVIDENCE, now=now)
        folded = TurnObservation(
            ProjectedTurnResult(
                harness=harness,
                session_id="session",
                provider_turn_id="turn-2",
                checkpoint_id="checkpoint-2" if harness == "meiva" else None,
            ),
            ProjectedTurnStatus.COMPLETED,
            keys,
            ended_at=now.isoformat(),
        )
        # A later scan reads the same record turn again.
        for _ in range(2):
            _ = write_projection(conn, folded, NO_EVIDENCE, now=now)
        assert read_projected_turn_inputs(conn, fault.turn_key) == (failed,)
        assert read_projected_turn_inputs(conn, folded.turn_key) == (answered,)
        assert resolve_members(conn, fault) == (failed,)


async def test_a_meiva_turn_that_also_took_a_failed_input_is_projected(tmp_path: Path) -> None:
    writes = delivery_writes(tmp_path.resolve(), asyncio.Event())
    failed = accept(writes, "failed", InboxDelivery.QUEUE)
    answered = accept(writes, "answered", InboxDelivery.QUEUE)
    clock = system_clock()
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        keys = {inbox: key for key, inbox in read_inbox_operation_ids(conn).items()}
    fault = observe_faulted_turn(
        "meiva", "session", "turn-1", (keys[failed],), "Quota reached.", clock.now()
    )
    folded = observe_meiva_turn(
        CommittedTurn(
            ref=TurnRef(session_id="session", turn_id="2", checkpoint_id="checkpoint"),
            status="completed",
            started_at=None,
            ended_at=clock.now(),
            inputs=tuple(
                CommittedInput(
                    input_key=keys[inbox], input_uuid=UUID(input_uuid(keys[inbox])), inbox_id=inbox
                )
                for inbox in (failed, answered)
            ),
            reply="answered",
            items=(),
            context=None,
        )
    )
    commit = await record_observations(
        writes, clock, lambda _agent, _harness: RecordProfile("meiva"), AGENT, (fault, folded), ()
    )
    assert commit.gaps == ()
    assert [turn.inbox_ids for turn in commit.turns] == [(failed,), (answered,)]


# A Codex app-server that dies when its first turn starts.
_DYING_CODEX = """
import json, os, sys
with open(os.path.join(os.environ["HOME"], "launches"), "a") as log:
    log.write("launch\\n")
for line in sys.stdin:
    frame = json.loads(line)
    if frame["method"] == "turn/start":
        sys.exit(1)
    if "id" in frame:
        thread = {"id": "00000000-0000-0000-0000-000000000007", "cwd": os.getcwd()}
        print(json.dumps({"id": frame["id"], "result": {"thread": thread}}), flush=True)
"""


@pytest.mark.parametrize("harness", [Harness.ANTIGRAVITY, Harness.CODEX])
async def test_a_harness_that_dies_without_a_record_does_not_repeat_its_offers(
    tmp_path: Path, harness: Harness
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = root / "cli"
    cli = _DYING_CODEX if harness is Harness.CODEX else _AGY_CLI.read_text(encoding="utf-8")
    _ = executable.write_text(f"#!{sys.executable}\n{cli}", encoding="utf-8")
    executable.chmod(0o700)
    (root / "exit-before-terminal").touch()
    config = HostHarnessConfig(
        harness,
        root,
        {"HOME": str(root)},
        executable,
        root,
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    driver, _ = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
    )

    def launches() -> int:
        return len((root / "launches").read_text(encoding="utf-8").splitlines())

    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        for tries, prompt in enumerate(("hello", "hello again"), start=1):
            inbox_id = accept(writes, prompt, InboxDelivery.QUEUE)
            await wait_for(
                lambda item=inbox_id: any(f"inbox #{item}:" in note for note in undecided(writes)),
                "the input with no record was not held",
            )
            for _ in range(5):
                wake.set()
                await asyncio.sleep(0.05)
            with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                assert read_projected_turn_for_inbox(conn, inbox_id) is None
                batches = read_delivery_batches(conn)
            if harness is Harness.CODEX:
                assert launches() == tries
            else:
                # Agy also starts a turn for the stop note. Count sends that carry the user input.
                sends = (
                    sent for path in root.rglob(LEDGER_NAME) for sent in load_ledger(path).sent
                )
                assert sum(inbox_id in batches[sent.key] for sent in sends) == 1
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_antigravity_refused_model_halts_admission_until_the_model_changes(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    executable = root / "agy"
    _ = executable.write_text(
        f"#!{sys.executable}\n{_AGY_CLI.read_text(encoding='utf-8')}", encoding="utf-8"
    )
    executable.chmod(0o700)
    _ = (root / "unknown-model").write_text("gemini-3.8-flash-medium", encoding="utf-8")
    config = HostHarnessConfig(
        Harness.ANTIGRAVITY,
        root,
        {"HOME": str(root)},
        executable,
        root,
        model="gemini-3.8-flash",
        reasoning_effort="medium",
        meiva_home=Path("/meiva-home"),
        settings=prompt_settings(),
    )
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    driver, runtime = external_driver(writes, clock, adapter, config)
    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        admit=driver.ready,
    )
    inbox_id = accept(writes, "hello", InboxDelivery.QUEUE)
    launches = root / "launches"
    database = writes.node.agent_state_dir / str(AGENT) / "agent.db"

    def failures() -> list[str]:
        with AGENT_DB.read(database, timeout_s=2) as conn:
            page = TimelineStoreV4().read_page(conn)
        return [item.payload for item in page.items if item.source == "status:failed"]

    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        # The Host halts the model first and notes the refusal after that.
        await wait_for(lambda: failures() != [], "the refused model was not noted")
        for _ in range(3):
            wake.set()
            await asyncio.sleep(0.1)
        assert len(launches.read_text(encoding="utf-8").splitlines()) == 1
        with AGENT_DB.read(database, timeout_s=2) as conn:
            assert read_projected_turn_for_inbox(conn, inbox_id) is None
        assert ["Unknown model ID" in payload for payload in failures()] == [True]
        assert not await driver.ready(AGENT)
        runtime.settings[AGENT] = replace(config, model="gemini-4-neon")
        assert await driver.ready(AGENT)
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


def _inbox_item(db_path: Path, store: TimelineStoreV4, inbox_id: int) -> TimelineItemV4:
    with AGENT_DB.read(db_path, timeout_s=2) as conn:
        item = store.get_item_by_inbox_id(conn, inbox_id)
    assert item is not None
    return item


def _assert_gap_settled(
    db_path: Path,
    store: TimelineStoreV4,
    user_inbox: int,
    peer_inbox: int,
    user_before_rev: str,
    peer_before_rev: str,
    published: Sequence[TimelineItemV4],
) -> None:
    user_after = _inbox_item(db_path, store, user_inbox)
    peer_after = _inbox_item(db_path, store, peer_inbox)
    with AGENT_DB.read(db_path, timeout_s=2) as conn:
        assert read_projected_turn_for_inbox(conn, user_inbox) is None
        assert read_projected_turn_for_inbox(conn, peer_inbox) is None
    assert user_after.status is TimelineItemStatus.COMPLETED
    assert int(user_after.rev) > int(user_before_rev)
    assert peer_after.status is TimelineItemStatus.COMPLETED
    assert int(peer_after.rev) > int(peer_before_rev)
    assert any(
        item.inbox_id == user_inbox and item.status is TimelineItemStatus.COMPLETED
        for item in published
    )


async def test_inbound_marks_completed_on_delivery_despite_projection_gap(tmp_path: Path) -> None:
    root = tmp_path.resolve()
    wake = asyncio.Event()
    writes = delivery_writes(root, wake)
    session = GapSession()
    driver = GapDriver(session)
    published: list[TimelineItemV4] = []
    delivery = DeliveryService(
        writes,
        system_clock(),
        driver,
        mint_selection=lambda: UUID(int=1).hex,
        publish_item=lambda _agent, item: published.append(item),
    )
    user_inbox = accept(writes, "rapid msg 1", InboxDelivery.STEER)
    peer_inbox = writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(f"agent:{AGENT}"),
            OperationKey("node-send-v2:peer-346"),
            InboxKind.PEER,
            "peer ping 2",
            delivery=InboxDelivery.STEER,
        )
    ).receipt.inbox_id

    store = TimelineStoreV4()
    db_path = writes.node.agent_state_dir / str(AGENT) / "agent.db"
    user_before = _inbox_item(db_path, store, user_inbox)
    peer_before = _inbox_item(db_path, store, peer_inbox)
    assert user_before.status is TimelineItemStatus.PENDING
    assert peer_before.status is TimelineItemStatus.PENDING

    stop = asyncio.Event()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    try:
        await wait_for(
            lambda: len(session.delivered_keys) == 1,
            "Batch was not handed to session.deliver()",
        )
        # Delivering and opening a turn must NOT mark inboxes completed before InputInContext.
        await asyncio.sleep(0.05)
        assert _inbox_item(db_path, store, user_inbox).status is TimelineItemStatus.PENDING
        assert _inbox_item(db_path, store, peer_inbox).status is TimelineItemStatus.PENDING
        await session.confirm_in_context("agy:gap-1", session.delivered_keys)
        await wait_for(
            lambda: (
                {item.inbox_id for item in published if item.status is TimelineItemStatus.COMPLETED}
                >= {user_inbox, peer_inbox}
            ),
            "Inbound items were not marked completed on InputInContext",
        )
        # Complete the turn and wait for live record projection to fail with the gap error.
        await session._events.put(TurnFaulted(turn_id="agy:gap-1", error="gap"))
        await wait_for(lambda: driver.projected, "Live projection did not execute")
        assert driver.projected
        _assert_gap_settled(
            db_path, store, user_inbox, peer_inbox, user_before.rev, peer_before.rev, published
        )
    finally:
        stop.set()
        wake.set()
        delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


class _OrderSession(GapSession):
    def __init__(self) -> None:
        super().__init__()
        self.turn_count = 0
        self.turn_keys: dict[int, list[str]] = {}
        self.steered_keys: list[str] = []
        self.steer_received = asyncio.Event()
        self.takes_steer = True

    async def deliver(self, inputs: Sequence[HarnessInput]) -> None:
        self.turn_count += 1
        keys = [entry.key for entry in inputs]
        self.turn_keys[self.turn_count] = keys
        await self._events.put(
            TurnStarted(
                turn_id=f"turn-{self.turn_count}",
                generation=0,
                origin=TurnOrigin.INPUT,
                keys=tuple(keys),
            )
        )

    async def steer(self, command: SteerCommand) -> bool:
        self.steered_keys.append(command.input.key)
        self.steer_received.set()
        return self.takes_steer


class _OrderFixture:
    def __init__(self, root: Path) -> None:
        self.wake = asyncio.Event()
        self.writes = delivery_writes(root, self.wake)
        self.session = _OrderSession()
        self.driver = OrderDriver(self.session)
        self.published: list[TimelineItemV4] = []
        self.store = TimelineStoreV4()
        self.db_path = self.writes.node.agent_state_dir / str(AGENT) / "agent.db"
        self._counter = 0
        self.delivery = DeliveryService(
            self.writes,
            system_clock(),
            self.driver,
            mint_selection=self._mint,
            publish_item=lambda _agent, item: self.published.append(item),
        )

    def _mint(self) -> str:
        self._counter += 1
        return UUID(int=4000 + self._counter).hex

    def append_step(self, item_id: str, kind: TimelineItemKind, payload: str) -> None:
        with self.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            _ = self.store.append_item(
                conn,
                TimelineItemWrite(
                    item_id=item_id,
                    kind=kind,
                    status=TimelineItemStatus.COMPLETED,
                    payload=payload,
                ),
            )

    def timeline_ids(self) -> list[str]:
        with AGENT_DB.read(self.db_path, timeout_s=2) as conn:
            return [item.item_id for item in self.store.read_page(conn, limit=50).items]

    def item_for(self, inbox_id: int) -> TimelineItemV4:
        with AGENT_DB.read(self.db_path, timeout_s=2) as conn:
            item = self.store.get_item_by_inbox_id(conn, inbox_id)
        assert item is not None
        return item

    async def wait_completed(self, inbox_id: int, message: str) -> None:
        await wait_for(
            lambda: any(
                item.inbox_id == inbox_id and item.status is TimelineItemStatus.COMPLETED
                for item in self.published
            ),
            message,
        )


async def test_managed_steer_and_queued_inputs_promote_to_tail_on_llm_entry(
    tmp_path: Path,
) -> None:
    fx = _OrderFixture(tmp_path.resolve())
    u1 = accept(fx.writes, "user 1", InboxDelivery.STEER)
    stop = asyncio.Event()
    worker = asyncio.create_task(fx.delivery.run_inbox(AGENT, fx.wake, stop))
    try:
        await wait_for(lambda: fx.session.turn_count == 1, "Turn 1 did not start")
        await asyncio.sleep(0.05)
        assert fx.item_for(u1).status is TimelineItemStatus.PENDING
        await fx.session.confirm_in_context("turn-1", fx.session.turn_keys[1])
        await fx.wait_completed(u1, "Turn 1 input did not complete on InputInContext")
        fx.append_step("w1", TimelineItemKind.REASONING, "worked 1")
        u2 = accept(fx.writes, "steer 2", InboxDelivery.STEER)
        fx.wake.set()
        _ = await asyncio.wait_for(fx.session.steer_received.wait(), WAIT_S)
        # Steer was handed to session.steer(), NOT yet in LLM context: remains pending.
        fx.append_step("w1b", TimelineItemKind.REASONING, "worked 1b")
        assert fx.item_for(u2).status is TimelineItemStatus.PENDING

        # Harness confirms steer entered LLM context: promotes strictly after w1b.
        await fx.session.confirm_in_context("turn-1", [fx.session.steered_keys[0]])
        await fx.wait_completed(u2, "Steered input did not complete on InputInContext")
        fx.append_step("w2", TimelineItemKind.REASONING, "worked 2")

        # User 3 queues while Turn 1 is still active; Turn 1 finishes with Assistant 1.
        u3 = accept(fx.writes, "queued 3", InboxDelivery.QUEUE)
        fx.append_step("a1", TimelineItemKind.ASSISTANT_MESSAGE, "assistant 1")
        await fx.session._events.put(TurnFaulted(turn_id="turn-1", error="done"))
        await wait_for(lambda: fx.session.turn_count == 2, "Turn 2 did not start")
        await asyncio.sleep(0.05)
        assert fx.item_for(u3).status is TimelineItemStatus.PENDING
        await fx.session.confirm_in_context("turn-2", fx.session.turn_keys[2])
        await fx.wait_completed(u3, "Queued Turn 2 input did not promote after InputInContext")
        fx.append_step("w3", TimelineItemKind.REASONING, "working 2")

        assert fx.timeline_ids() == [
            f"inbox:{u1}",
            "w1",
            "w1b",
            f"inbox:{u2}",
            "w2",
            "a1",
            f"inbox:{u3}",
            "w3",
        ]
        assert [i for i in fx.published if i.inbox_id == u2][-1].seq == fx.item_for(u2).seq
        assert [i for i in fx.published if i.inbox_id == u3][-1].seq == fx.item_for(u3).seq
    finally:
        stop.set()
        fx.wake.set()
        fx.delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)


async def test_an_input_the_session_did_not_take_is_withdrawn_and_sent_again(
    tmp_path: Path,
) -> None:
    fx = _OrderFixture(tmp_path.resolve())
    _ = accept(fx.writes, "user 1", InboxDelivery.STEER)
    stop = asyncio.Event()
    worker = asyncio.create_task(fx.delivery.run_inbox(AGENT, fx.wake, stop))
    try:
        await wait_for(lambda: fx.session.turn_count == 1, "Turn 1 did not start")
        await fx.session.confirm_in_context("turn-1", fx.session.turn_keys[1])
        fx.session.takes_steer = False
        _ = accept(fx.writes, "steer 2", InboxDelivery.STEER)
        await wait_for(lambda: bool(fx.driver.withdrawn), "The refused steer was not withdrawn")
        refused = fx.driver.withdrawn[0]
        await fx.session._events.put(TurnFaulted(turn_id="turn-1", error="done"))
        await wait_for(lambda: fx.session.turn_count == 2, "The refused steer was not sent again")
        assert fx.session.turn_keys[2] == [refused]
        assert refused == fx.session.steered_keys[0]
        assert len(fx.driver.withdrawn) == len(fx.session.steered_keys)
    finally:
        stop.set()
        fx.wake.set()
        fx.delivery.wake_all()
        await asyncio.wait_for(worker, WAIT_S)
