"""Delivery batching on the external CLI path: queue + steer primitives in arrival order."""

from __future__ import annotations

import asyncio
import json
import re
import sys
from collections.abc import AsyncGenerator, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.composer.tests.input_contexts import input_context
from meiva_meta_harness.agent_host.invocation.external.host_harness import HostHarnessAdapter
from meiva_meta_harness.agent_host.invocation.external.host_projection import ExternalRecordSource
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
    PreviousTurn,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import LocalRoutes
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from meiva_meta_harness.agent_host.invocation.host_runtime.serve.delivery_loop.delivery_driver import (
    HostDrivers,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.tests.host_fixture import external_driver
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.projected_turn import ProjectedTurnStatus
from meiva_meta_harness.agent_host.invocation.provider.session_config import HostHarnessConfig
from meiva_meta_harness.agent_host.invocation.provider.tests.prompt_fixture import prompt_settings
from meiva_meta_harness.agent_host.invocation.settlement.delivery_store import (
    read_delivery_batches,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    latest_projected_turn,
    read_projected_turn_for_inbox,
    read_projected_turn_inputs,
)
from meiva_meta_harness.domain.inbox.host_write import (
    HostWake,
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_facts
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.to_user.host_links import LinkedFilePolicy
from meiva_meta_harness.domain.to_user.host_workspace import HostWorkspaceRead
from meiva_meta_harness.storage.schemas.agent import AGENT_DB

_CLI = Path(__file__).parents[2] / "provider" / "tests" / "host_claude_cli.py"


def _host(path: Path, wakes: HostWake) -> HostLocalWrites:
    (path / str(AGENT)).mkdir(parents=True, exist_ok=True)
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _, target: target == AGENT, wakes)
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


def _config(root: Path) -> HostHarnessConfig:
    workspace, provider = root / "work", root / ".claude"
    workspace.mkdir()
    provider.mkdir()
    stub = root / "claude"
    _ = stub.write_text(f"#!{sys.executable}\n{_CLI.read_text(encoding='utf-8')}", encoding="utf-8")
    stub.chmod(0o700)
    return HostHarnessConfig(
        Harness.CLAUDE_CODE,
        workspace,
        {"HOME": str(root)},
        stub,
        provider,
        meiva_home=root / "meiva-home",
        settings=prompt_settings(),
    )


class _Host:
    def __init__(
        self,
        root: Path,
        writes: HostLocalWrites,
        config: HostHarnessConfig,
        adapter: HostHarnessAdapter,
        driver: HostDrivers,
        delivery: DeliveryService,
        wake: asyncio.Event,
        stop: asyncio.Event,
        worker: asyncio.Task[None],
    ) -> None:
        self.reader: ProjectionReader
        self.root, self.writes, self.config = root, writes, config
        self.adapter, self.driver, self.delivery = adapter, driver, delivery
        self.wake, self.stop, self.worker = wake, stop, worker

    def accept(self, text: str, delivery: InboxDelivery = InboxDelivery.STEER) -> int:
        request = InboundRequest(
            AGENT,
            OriginPrincipal("user:fixture"),
            OperationKey(f"node-send-v2:{text}"),
            InboxKind.USER,
            text,
            delivery=delivery,
        )
        return self.writes.accept(request).receipt.inbox_id

    async def close(self) -> None:
        self.stop.set()
        self.wake.set()
        self.delivery.wake_all()
        await asyncio.wait_for(self.worker, 5)

    def record_text(self) -> str:
        slug = "".join(c if c.isalnum() else "-" for c in str(self.config.workspace))
        records = self.config.provider_home / "projects" / slug
        return "\n".join(path.read_text(encoding="utf-8") for path in records.glob("*.jsonl"))

    def release(self, name: str) -> None:
        slug = "".join(c if c.isalnum() else "-" for c in str(self.config.workspace))
        (self.config.provider_home / "projects" / slug / name).touch()


@dataclass(frozen=True)
class _Rig:
    """What outlives a Host process: its root, databases, wake channel and Agent profile."""

    root: Path
    writes: HostLocalWrites
    config: HostHarnessConfig
    wake: asyncio.Event


def _rig(tmp_path: Path) -> _Rig:
    root = tmp_path.resolve()
    host_dir = root / "host"
    host_dir.mkdir()
    wake = asyncio.Event()
    loop = asyncio.get_running_loop()

    class _QueuedWake:
        def wake(self, agent: UUID) -> None:
            del agent
            _ = loop.call_soon_threadsafe(wake.set)

    return _Rig(root, _host(host_dir, _QueuedWake()), _config(root), wake)


@asynccontextmanager
async def _process(
    rig: _Rig, *, block_new_claims: Callable[[], bool] | None = None
) -> AsyncGenerator[_Host]:
    """One Host process over the machine; leaving the block is its shutdown."""
    writes, config, wake = rig.writes, rig.config, rig.wake
    clock = system_clock()
    adapter = HostHarnessAdapter(
        {AGENT: config}, writes, clock=clock, input_context=input_context(writes, clock)
    )
    prices = load_price_book()
    driver = external_driver(writes, clock, adapter, config, prices=prices)

    async def previous_turn(agent: UUID) -> PreviousTurn | None:
        with writes.local_turn_transaction(agent, write=False) as (conn, _):
            turn = latest_projected_turn(conn)
        return None if turn is None else PreviousTurn(turn.result, None)

    delivery = DeliveryService(
        writes,
        clock,
        driver,
        mint_selection=lambda: UUID(int=123).hex,
        sender_lookup=lambda _agent: lambda _uuid: (None, None),
        previous_turn=previous_turn,
        admit=driver.ready,
        block_new_claims=block_new_claims,
    )
    stop = asyncio.Event()
    wake.set()
    worker = asyncio.create_task(delivery.run_inbox(AGENT, wake, stop))
    host = _Host(rig.root, writes, config, adapter, driver, delivery, wake, stop, worker)
    host.reader = driver.harness.projection
    try:
        yield host
    finally:
        await host.close()


@asynccontextmanager
async def _hosted(
    tmp_path: Path,
) -> AsyncGenerator[_Host]:
    async with _process(_rig(tmp_path)) as host:
        yield host


async def _wait_until(predicate: Callable[[], bool], message: str) -> None:
    for _ in range(500):
        if predicate():
            return
        await asyncio.sleep(0.02)
    pytest.fail(message)


def _launches(config: HostHarnessConfig) -> list[tuple[str, str]]:
    path = config.provider_home / "launches"
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    return [(mode, session) for mode, session, _pid in (line.split() for line in lines)]


async def test_a_session_stopped_before_its_first_input_starts_fresh(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    config = rig.config
    source = ExternalRecordSource("claude_code", config.provider_home, config.workspace)
    # The Host starts draining while the session opens: it is bound and never sent an input.
    async with _process(rig, block_new_claims=lambda: bool(_launches(config))) as first:
        only = first.accept("First input", InboxDelivery.STEER)
        await _wait_until(
            lambda: bool(first.adapter.bound_sessions(AGENT, source)), "the session never bound"
        )
    ((mode, session),) = _launches(config)
    assert mode == "new"

    async with _process(rig) as second:
        turn = await _wait_turn(second.writes, only)
        assert turn.status is ProjectedTurnStatus.COMPLETED
    assert _launches(config)[1:] == [("new", session)]


def _session_record(config: HostHarnessConfig) -> Path:
    ((_, session),) = _launches(config)
    (record,) = (config.provider_home / "projects").glob(f"*/{session}.jsonl")
    return record


def _refusals(writes: HostLocalWrites) -> list[str]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT payload FROM timeline_items WHERE item_id LIKE 'session-refused:%'"
            ).fetchall()
        )
    result: list[str] = []
    for row in rows:
        match row:
            case (object() as payload,):
                result.append(str(payload))
            case other:
                raise AssertionError(f"Expected 1-column payload row, got {other!r}")
    return result


@pytest.mark.parametrize("lost", ["the record", "the last completed turn"])
async def test_a_record_without_the_last_completed_turn_refuses_the_first_session(
    tmp_path: Path, lost: str
) -> None:
    rig = _rig(tmp_path)
    async with _process(rig) as first:
        done = first.accept("First input", InboxDelivery.STEER)
        _ = await _wait_turn(first.writes, done)
    record = _session_record(rig.config)
    if lost == "the record":
        record.unlink()
    else:
        _ = record.write_text(record.read_text(encoding="utf-8").splitlines(keepends=True)[0])

    async with _process(rig) as second:
        # An Agent nobody uses keeps quiet about it.
        await second.delivery.quiesce(AGENT)
        assert _refusals(second.writes) == []
        pending = second.accept("Second input", InboxDelivery.STEER)
        await _wait_until(lambda: AGENT in second.driver.config_halts, "no halt")
        for _ in range(3):
            second.wake.set()
            await asyncio.sleep(0.1)
        assert _launches(rig.config)[1:] == []
        assert not await second.driver.ready(AGENT)
        (refusal,) = _refusals(second.writes)
        assert "The projected turn is missing from its provider record" in refusal
        with AGENT_DB.read(
            second.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_for_inbox(conn, pending) is None


async def _wait_turn(
    writes: HostLocalWrites, inbox_id: int, *, status: ProjectedTurnStatus | None = None
):
    for _ in range(500):
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            turn = read_projected_turn_for_inbox(conn, inbox_id)
        if turn is not None and turn.published and (status is None or turn.status is status):
            return turn
        await asyncio.sleep(0.02)
    pytest.fail(f"inbox #{inbox_id} was not projected and published")


async def _wait_batch(writes: HostLocalWrites, members: tuple[int, ...]) -> None:
    for _ in range(500):
        with AGENT_DB.read(
            writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            if members in read_delivery_batches(conn).values():
                return
        await asyncio.sleep(0.02)
    pytest.fail(f"batch {members} was never recorded")


async def _wait_record(host: _Host, text: str) -> None:
    for _ in range(500):
        if text in host.record_text():
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"record never contained {text!r}")


async def test_steer_while_idle_starts_the_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        only = host.accept("Idle steer", InboxDelivery.STEER)
        turn = await _wait_turn(host.writes, only)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (only,)
        assert await host.reader.read_latest_reply(AGENT) == "reply 1: Idle steer"


async def test_queue_then_steer_batches_both_into_the_running_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture absorb next message", InboxDelivery.STEER)
        await _wait_record(host, "fixture absorb next message")
        queued = host.accept("Queued input", InboxDelivery.QUEUE)
        steered = host.accept("Steered input", InboxDelivery.STEER)
        await _wait_batch(host.writes, (queued, steered))
        turn = await _wait_turn(host.writes, steered)
        root_turn = await _wait_turn(host.writes, root_id)
        assert turn.turn_key == root_turn.turn_key
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (root_id, queued, steered)
            batches = read_delivery_batches(conn)
        assert sorted(batches.values()) == [(root_id,), (queued, steered)]
        record = host.record_text()
        assert record.index("Queued input") < record.index("Steered input")
        reply = await host.reader.read_latest_reply(AGENT)
        assert reply is not None and "reply 1:" in reply


async def test_steer_then_queue_keeps_the_queue_for_the_next_turn(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture absorb next message", InboxDelivery.STEER)
        await _wait_record(host, "fixture absorb next message")
        steered = host.accept("Steered input", InboxDelivery.STEER)
        await _wait_batch(host.writes, (steered,))
        queued = host.accept("Queued input", InboxDelivery.QUEUE)
        steered_turn = await _wait_turn(host.writes, steered)
        queued_turn = await _wait_turn(host.writes, queued)
        root_turn = await _wait_turn(host.writes, root_id)
        assert steered_turn.turn_key == root_turn.turn_key
        assert queued_turn.turn_key != steered_turn.turn_key
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, steered_turn.turn_key) == (root_id, steered)
            assert read_projected_turn_inputs(conn, queued_turn.turn_key) == (queued,)
            assert sorted(read_delivery_batches(conn).values()) == [
                (root_id,),
                (steered,),
                (queued,),
            ]


async def test_two_queued_rows_start_one_next_turn_in_order(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture stream reply", InboxDelivery.STEER)
        await _wait_record(host, "fixture stream reply")
        first = host.accept("First queued", InboxDelivery.QUEUE)
        second = host.accept("Second queued", InboxDelivery.QUEUE)
        await asyncio.sleep(0.2)
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert list(read_delivery_batches(conn).values()) == [(root_id,)]
        host.release("release-stream-fixture")
        first_turn = await _wait_turn(host.writes, first)
        second_turn = await _wait_turn(host.writes, second)
        root_turn = await _wait_turn(host.writes, root_id)
        assert first_turn.turn_key == second_turn.turn_key != root_turn.turn_key
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, second_turn.turn_key) == (first, second)
            assert sorted(read_delivery_batches(conn).values()) == [
                (root_id,),
                (first, second),
            ]
        record = host.record_text()
        assert record.index("First queued") < record.index("Second queued")


async def test_compact_drains_earlier_chat_only(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        root_id = host.accept("fixture stream reply", InboxDelivery.STEER)
        await _wait_record(host, "fixture stream reply")
        before = host.accept("Queued before compact", InboxDelivery.QUEUE)
        await host.delivery.queue_compact(AGENT, "compact-fixture")
        after = host.accept("Queued after compact", InboxDelivery.QUEUE)
        host.release("release-stream-fixture")
        before_turn = await _wait_turn(host.writes, before)
        after_turn = await _wait_turn(host.writes, after)
        assert before_turn.turn_key != after_turn.turn_key
        with host.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert list(read_delivery_batches(conn).values()) == [(root_id,), (before,), (after,)]
            assert conn.execute("SELECT COUNT(*) FROM host_projected_turns").fetchone() == (3,)
            assert conn.execute(
                "SELECT COUNT(*) FROM timeline_items WHERE source_key LIKE 'host-compact:%'"
            ).fetchone() == (1,)
            # A compaction is no message, so nobody waits for a reply to it.
            assert {
                fact.kind for fact in read_inbound_facts(conn, AGENT, after_id=0, limit=10)
            } == {InboxKind.USER}


async def test_linked_workspace_reply_runs_through_local_routes(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("See [report](report.md)")
        turn = await _wait_turn(host.writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        _ = (host.config.workspace / "report.md").write_text("linked report body", encoding="utf-8")
        routes = LocalRoutes(
            host.writes,
            host.delivery,
            {AGENT: Harness.CLAUDE_CODE},
            OriginPrincipal("user:fixture"),
            workspaces={AGENT: host.config.workspace},
            linked_files=LinkedFilePolicy(host.root, darwin=False),
            projection=host.reader,
        )
        body = (
            HostWorkspaceRead(
                agent=AGENT,
                mode="content",
                path="report.md",
                source_item_id=turn.reply_item_id,
            )
            .model_dump_json()
            .encode()
        )
        status_code, response, _content_type = await routes.apply_user(
            "workspace_files",
            AGENT,
            body,
        )
        assert status_code == 200
        payload = object_of(json.loads, response)
        assert is_object_dict(payload)
        assert payload["binary"] is False
        assert payload["content"] == "linked report body"


async def test_unreadable_record_fails_the_turn_and_records_a_gap(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("fixture unreadable record")
        for _ in range(250):
            with host.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                assert read_projected_turn_for_inbox(conn, inbox_id) is None
                if conn.execute(
                    "SELECT 1 FROM timeline_items WHERE source = 'projection_gap'"
                ).fetchall():
                    return
            await asyncio.sleep(0.02)
        pytest.fail("The unreadable record did not create a projection gap")


async def test_delivered_turn_updates_host_usage_and_activity(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("usage fixture")
        turn = await _wait_turn(host.writes, inbox_id)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        for _ in range(250):  # The usage is booked after the turn is recorded.
            with AGENT_DB.read(
                host.writes.node.agent_state_dir / str(AGENT) / "agent.db",
                timeout_s=2,
            ) as conn:
                row = object_of(
                    conn.execute(
                        "SELECT SUM(tokens_in), SUM(calls) FROM host_llm_usage_ledger"
                    ).fetchone
                )
            match row:
                case (int() as used, int() as calls):
                    assert used > 0 and calls > 0
                    return
                case _:
                    await asyncio.sleep(0.02)
        pytest.fail("The turn did not write canonical usage")


def _booked_calls(writes: HostLocalWrites) -> Sequence[object]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return object_sequence(conn.execute("SELECT call_id FROM host_llm_usage_ledger").fetchall())


async def test_a_call_is_booked_while_its_turn_still_runs(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        inbox_id = host.accept("fixture work step")
        # The CLI holds the turn open after its first call.
        await _wait_until(lambda: len(_booked_calls(host.writes)) == 1, "the call was not booked")
        assert host.delivery.running_turn_id(AGENT) is not None
        host.release("release-work-fixture")
        _ = await _wait_turn(host.writes, inbox_id)


async def test_startup_books_a_call_the_last_host_did_not_see(tmp_path: Path) -> None:
    rig = _rig(tmp_path)
    async with _process(rig) as first:
        _ = await _wait_turn(first.writes, first.accept("First input"))
    booked = len(_booked_calls(rig.writes))
    ((_, session),) = _launches(rig.config)
    (record,) = (rig.config.provider_home / "projects").glob(f"*/{session}.jsonl")
    (row,) = [line for line in record.read_text().splitlines() if '"assistant"' in line]
    with record.open("a") as stream:
        _ = stream.write(re.sub(r'"id": "msg-[^"]*"', '"id": "msg-late"', row) + "\n")

    async with _process(rig) as second:
        await second.driver.startup(AGENT)
    assert len(_booked_calls(rig.writes)) == booked + 1


def _gap_notes(writes: HostLocalWrites) -> list[object]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT payload FROM timeline_items WHERE source = 'projection_gap'"
            ).fetchall()
        )
    result: list[object] = []
    for row in rows:
        match row:
            case (object() as payload,):
                result.append(payload)
            case other:
                raise AssertionError(f"Expected 1-column payload row, got {other!r}")
    return result


def _own_turns(writes: HostLocalWrites) -> list[tuple[int, ...]]:
    """The inputs of each turn the CLI started by itself."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_sequence(
            conn.execute(
                "SELECT turn_key FROM host_projected_turns WHERE origin = 'harness'"
            ).fetchall()
        )
        result: list[tuple[int, ...]] = []
        for row in rows:
            match row:
                case (object() as key,):
                    result.append(read_projected_turn_inputs(conn, str(key)))
                case other:
                    raise AssertionError(f"Expected 1-column turn_key row, got {other!r}")
        return result


async def test_a_message_that_joins_a_sub_agents_turn_is_settled(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        first = await _wait_turn(host.writes, host.accept("fixture messaging sub-agent"))
        host.release("release-message-fixture")
        await _wait_until(lambda: host.delivery.running_turn_id(AGENT) is not None, "no own turn")
        joined = host.accept("Joined input")
        turn = await _wait_turn(host.writes, joined, status=ProjectedTurnStatus.COMPLETED)
        assert turn.turn_key != first.turn_key
        assert _own_turns(host.writes) == [(joined,)]
        # Every later projection reads the whole record again.
        _ = await _wait_turn(host.writes, host.accept("Next input"))
        assert _gap_notes(host.writes) == []


@pytest.mark.parametrize("read_early", [False, True])
async def test_an_own_turn_that_compacted_leaves_no_gap(tmp_path: Path, read_early: bool) -> None:
    async with _hosted(tmp_path) as host:
        _ = await _wait_turn(host.writes, host.accept("fixture compacting background task"))
        host.release("release-compact-fixture")
        await _wait_record(host, "compacting background done")
        if read_early:
            # The reading the compaction asked for can find the turn closed before the CLI says so.
            (session,) = host.driver.harness.sessions
            _ = await host.driver.project(
                AGENT, session, writer_alive=True, terminal=None, submitted=()
            )
            assert _own_turns(host.writes) == [()]
        host.release("release-answer-fixture")
        await _wait_until(lambda: host.delivery.running_turn_id(AGENT) is None, "still running")
        await host.delivery.quiesce(AGENT)
        assert "Standing context from Meiva Multi-Harness Runtime (MMHR):" in host.record_text()
        assert _own_turns(host.writes) == [()]
        assert _gap_notes(host.writes) == []


def _quiet_notice(writes: HostLocalWrites, key: str) -> int:
    return writes.store_notice(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey(key),
            InboxKind.SYSTEM_NOTICE,
            f"quiet fixture notice {key}",
            payload_json=QUIET_NOTICE_PAYLOAD,
        )
    ).receipt.inbox_id


def _timeline_row(writes: HostLocalWrites, inbox_id: int) -> tuple[object, ...] | None:
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        row = object_of(
            conn.execute(
                "SELECT seq, status FROM timeline_items WHERE inbox_id = ?", (inbox_id,)
            ).fetchone
        )
    match row:
        case None:
            return None
        case (object() as seq, object() as status):
            return (seq, status)
        case other:
            raise AssertionError(f"Expected (seq, status) row or None, got {other!r}")


async def test_a_quiet_notice_opens_no_turn_but_joins_the_next_one_after_a_restart(
    tmp_path: Path,
) -> None:
    rig = _rig(tmp_path)
    async with _process(rig) as first:
        notice_id = _quiet_notice(first.writes, "quiet-notice")
        await asyncio.sleep(0.2)
        assert _launches(rig.config) == []
        assert first.delivery.running_turn_id(AGENT) is None
        # A quiet notice waits for no turn: its timeline row is completed from the start.
        shown = _timeline_row(first.writes, notice_id)
        assert shown is not None and shown[1] == "completed"

    # A Host restart wakes every lane; the stored notice still opens no turn of its own.
    async with _process(rig) as second:
        await asyncio.sleep(0.2)
        assert _launches(rig.config) == []
        with AGENT_DB.read(
            second.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_delivery_batches(conn) == {}

        normal = second.accept("Hello after quiet notice")
        await _wait_batch(second.writes, (notice_id, normal))
        turn = await _wait_turn(second.writes, normal)
        assert turn.status is ProjectedTurnStatus.COMPLETED
        with AGENT_DB.read(
            second.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert read_projected_turn_inputs(conn, turn.turn_key) == (notice_id, normal)
        record = second.record_text()
        assert record.index("quiet fixture notice quiet-notice") < record.index(
            "Hello after quiet notice"
        )
        # The turn that read it neither moved the row nor changed its status.
        assert _timeline_row(second.writes, notice_id) == shown


async def test_a_quiet_notice_does_not_hold_up_compaction(tmp_path: Path) -> None:
    async with _hosted(tmp_path) as host:
        notice_id = _quiet_notice(host.writes, "quiet-compact")
        await asyncio.sleep(0.2)
        assert _launches(host.config) == []

        await host.delivery.queue_compact(AGENT, "compact-quiet")
        await _wait_until(lambda: _compact_items(host.writes) == 1, "compaction did not run")
        assert host.delivery.running_turn_id(AGENT) is None
        row = _timeline_row(host.writes, notice_id)
        assert row is not None and row[1] == "completed"
        with AGENT_DB.read(
            host.writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2
        ) as conn:
            assert conn.execute("SELECT COUNT(*) FROM host_projected_turns").fetchone() == (0,)


def _compact_items(writes: HostLocalWrites) -> int:
    with AGENT_DB.read(writes.node.agent_state_dir / str(AGENT) / "agent.db", timeout_s=2) as conn:
        row = object_of(
            conn.execute(
                "SELECT COUNT(*) FROM timeline_items WHERE source_key LIKE 'host-compact:%'"
            ).fetchone
        )
    match row:
        case None:
            return 0
        case (int() as count,):
            return count
        case other:
            raise AssertionError(f"Expected integer count row or None, got {other!r}")
