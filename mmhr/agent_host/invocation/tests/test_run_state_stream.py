"""An open page learns from its conversation stream alone when a turn starts and ends, and when a
file it shows changes."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from itertools import count
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

import pytest
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline.timeline_v4 import (
    FileChangedFrame,
    ItemUpsertFrame,
    RunStateFrame,
    TimelineItemStatus,
    TimelineItemV4,
    TimelineStreamFrame,
)
from base.api_contracts.harness.arp.events import (
    SessionFailed,
    TimelineItemAdded,
    TurnCompleted,
    TurnFaulted,
)
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.host.capabilities.host_capability_wire.agents.self import ReadSelfTimeline
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness import Usage
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import HostLocalWrites
from mmhr.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileWatch,
)
from mmhr.agent_host.invocation.host_runtime.routes import LocalRoutes
from mmhr.agent_host.invocation.host_runtime.serve.delivery import DeliveryService
from mmhr.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from mmhr.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.settlement.delivery_store import read_delivery_batches
from mmhr.agent_host.invocation.tests.delivery_fixture import (
    GapSession,
    OrderDriver,
    accept,
    delivery_writes,
    wait_for,
    wait_found,
)
from mmhr.domain.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from mmhr.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from mmhr.domain.timeline.v4_store import TimelineStoreV4
from mmhr.domain.to_user.file_watch import WatchedDocument, WatchTarget
from mmhr.domain.to_user.host_workspace import HostFileTarget

_TURN = "agy:gap-1"
_FIRST, _SECOND = (UUID(int=number).hex for number in (4001, 4002))
_IDLE = RunStateFrame(run_status="idle")
_FRAME: TypeAdapter[TimelineStreamFrame] = TypeAdapter(TimelineStreamFrame)


class _Host:
    """One run of the Host over an Agent's database, with its conversation streams."""

    def __init__(self, writes: HostLocalWrites, wake: asyncio.Event, harness: Harness) -> None:
        self.writes, self.wake = writes, wake
        self.session = GapSession()
        self.session.harness = harness.value
        turns = count(4001)
        self.streams = ConversationStreams()
        self.delivery = DeliveryService(
            writes,
            system_clock(),
            OrderDriver(self.session),
            mint_selection=lambda: UUID(int=next(turns)).hex,
            publish_item=self.streams.publish_upsert,
            publish_delta=self.streams.publish_delta,
            timeline_changed=self.streams.changed,
        )
        self.routes = LocalRoutes(
            writes,
            self.delivery,
            {AGENT: harness},
            OriginPrincipal("user:fixture"),
            projection=ProjectionReader(writes),
        )

        async def resolve(alias: int) -> UUID | None:
            del alias
            return AGENT

        self.conversation = LocalConversation(
            writes, self.streams, resolve, self.routes.read_run, LocalFileWatch({}).follow
        )

    @asynccontextmanager
    async def serve(self) -> AsyncGenerator[None]:
        stop = asyncio.Event()
        worker = asyncio.create_task(self.delivery.run_inbox(AGENT, self.wake, stop))
        try:
            yield
        finally:
            stop.set()
            self.wake.set()
            await asyncio.wait_for(worker, 5)

    async def end_turn(self, how: str) -> None:
        match how:
            case "completed":
                await self.session._events.put(
                    TurnCompleted(
                        turn_id=_TURN,
                        session_id=None,
                        text="",
                        subtype="success",
                        is_error=False,
                        interrupted=False,
                        stop_reason=None,
                        num_turns=1,
                        duration_ms=1,
                        usage=Usage(),
                        cost_usd=None,
                        cumulative_cost_usd=None,
                        permission_denials=(),
                    )
                )
            case "failed":
                await self.session._events.put(TurnFaulted(_TURN, "The provider refused"))
            case "stopped":
                assert await self.delivery.request_cancel(AGENT, turn_id=_FIRST)
            case _:
                await self.session._events.put(SessionFailed("The harness exited"))

    def head_rev(self) -> int:
        with self.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return TimelineStoreV4().head_cursor(conn)[1]


def _running(turn: str, *inputs: int) -> RunStateFrame:
    return RunStateFrame(run_status="running", active_turn_id=turn, active_turn_inbox_ids=inputs)


async def _until(frames: AsyncIterator[bytes], *runs: RunStateFrame) -> int:
    """Read up to the next run state, one of `runs`; the highest row revision on the way."""
    rev = 0
    async with asyncio.timeout(5):
        async for raw in frames:
            if raw.startswith(b":"):
                continue
            frame = _FRAME.validate_json(raw.split(b"data: ", 1)[1])
            if isinstance(frame, ItemUpsertFrame) and raw.startswith(b"id: "):
                rev = max(rev, int(frame.rev))
            if isinstance(frame, RunStateFrame):
                assert frame.replay_head_rev is not None
                rev = max(rev, int(frame.replay_head_rev))
                run = frame.model_copy(
                    update={
                        "turn_started_at": None,
                        "replay_head_rev": None,
                        "preview_turn_ids": None,
                    }
                )
                # A turn's start follows once its record is written.
                if run.run_status == "running" and (
                    frame.turn_started_at is None or run not in runs
                ):
                    continue
                assert run in runs
                return rev
    raise AssertionError("The stream closed before the run state changed")


@pytest.mark.parametrize("harness", [Harness.MEIVA, Harness.CLAUDE_CODE])
@pytest.mark.parametrize("ending", ["completed", "failed", "stopped", "exited"])
async def test_a_page_is_told_when_a_turn_starts_and_however_it_ends(
    tmp_path: Path, harness: Harness, ending: str
) -> None:
    wake = asyncio.Event()
    host = _Host(delivery_writes(tmp_path.resolve(), wake), wake, harness)
    async with host.serve(), host.conversation.open_local(AGENT, after_rev=0) as frames:
        _ = await _until(frames, _IDLE)
        first = accept(host.writes, "go", InboxDelivery.STEER)
        seen = await _until(frames, _running(_FIRST, first))
        await host.session.confirm_in_context(_TURN, host.session.delivered_keys)
        await host.end_turn(ending)
        if ending == "exited":
            # The Host resumes the work at once, so the page may see only the turn that does.
            _ = await _until(frames, _IDLE, _running(_SECOND, first))
            return
        rev = max(seen, await _until(frames, _IDLE))
        # State frames can change without writing any timeline row.
        await wait_for(lambda: host.head_rev() == rev, "The page misses rows of the turn")


@pytest.mark.parametrize("harness", [Harness.MEIVA, Harness.CLAUDE_CODE])
async def test_a_page_that_reconnects_after_the_host_was_killed_learns_the_turn_is_over(
    tmp_path: Path, harness: Harness
) -> None:
    wake = asyncio.Event()
    writes = delivery_writes(tmp_path.resolve(), wake)
    killed = _Host(writes, wake, harness)
    async with killed.serve():
        async with killed.conversation.open_local(AGENT, after_rev=0) as frames:
            _ = await _until(frames, _IDLE)
            first = accept(writes, "go", InboxDelivery.STEER)
            seen = await _until(frames, _running(_FIRST, first))
        # The database as the kill leaves it: the turn is still open in it.
        again = _Host(writes, asyncio.Event(), harness)
        async with again.conversation.open_local(AGENT, after_rev=seen) as frames:
            _ = await _until(frames, _IDLE)


@pytest.mark.parametrize("harness", list(Harness))
async def test_a_page_sees_steer_pickup_before_the_turn_is_projected(
    tmp_path: Path, harness: Harness
) -> None:
    wake = asyncio.Event()
    host = _Host(delivery_writes(tmp_path.resolve(), wake), wake, harness)
    async with host.serve(), host.conversation.open_local(AGENT, after_rev=0) as frames:
        _ = await _until(frames, _IDLE)
        first = accept(host.writes, "go", InboxDelivery.STEER)
        _ = await _until(frames, _running(_FIRST, first))
        await _work(host, "before")
        queued = host.writes.accept(
            InboundRequest(
                AGENT,
                OriginPrincipal(f"agent:{OTHER_AGENT}"),
                OperationKey("queued-peer"),
                InboxKind.PEER,
                "Wait for context",
                delivery=InboxDelivery.QUEUE,
            )
        ).receipt.inbox_id
        steered = accept(host.writes, "follow up", InboxDelivery.STEER)

        def offered() -> str | None:
            with host.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
                return next(
                    (
                        key
                        for key, ids in read_delivery_batches(conn).items()
                        if ids == (queued, steered)
                    ),
                    None,
                )

        key = await wait_found(offered, "The steer did not take the queued input")
        waiting = accept(host.writes, "next turn", InboxDelivery.QUEUE)
        before = await host.routes.read_self_timeline(AGENT, ReadSelfTimeline())
        assert before.active_turn_inbox_ids == (first,)

        await host.session.confirm_in_context(_TURN, (key,))
        _ = await _until(frames, _running(_FIRST, first, queued, steered))
        after = await host.routes.read_self_timeline(AGENT, ReadSelfTimeline())
        assert after.active_turn_inbox_ids == (first, queued, steered)
        assert {
            item.inbox_id for item in after.items if item.status is TimelineItemStatus.PENDING
        } == {
            first,
            queued,
            steered,
            waiting,
        }

        await _work(host, "after")
        _ = await _preview_rows(frames, "after")
        async with host.conversation.open_local(AGENT, after_rev=host.head_rev()) as reconnected:
            previews = await _preview_rows(reconnected, "after")
        assert [
            (item.payload, item.inbox_id)
            for item in sorted(previews, key=lambda item: int(item.seq))
        ] == [("", first), ("before", None), ("", queued), ("", steered), ("after", None)]


async def _work(host: _Host, name: str) -> None:
    await host.session._events.put(
        TimelineItemAdded(_TURN, TimelineItem(item_id=name, kind="reasoning", payload=name))
    )


async def _preview_rows(frames: AsyncIterator[bytes], through: str) -> list[TimelineItemV4]:
    rows: list[TimelineItemV4] = []
    async with asyncio.timeout(5):
        async for raw in frames:
            if raw.startswith(b":"):
                continue
            frame = _FRAME.validate_json(raw.split(b"data: ", 1)[1])
            if isinstance(frame, ItemUpsertFrame) and frame.item.item_id.startswith("preview:"):
                rows.append(frame.item)
                if frame.item.payload == through:
                    break
    return rows


async def _heard(frames: AsyncIterator[bytes], *expected: int) -> None:
    """Read until every watched file in `expected` was named."""
    waiting = set(expected)
    async with asyncio.timeout(10):
        async for raw in frames:
            if raw.startswith(b":"):
                continue
            frame = _FRAME.validate_json(raw.split(b"data: ", 1)[1])
            if isinstance(frame, FileChangedFrame):
                waiting.discard(frame.watch)
            if not waiting:
                return


async def test_a_page_hears_of_each_change_of_a_shown_file_until_its_stream_ends(
    tmp_path: Path,
) -> None:
    root = tmp_path.resolve()
    workspace = root / "workspace"
    workspace.mkdir()
    report = workspace / "report.md"
    _ = report.write_text("first")
    writes = delivery_writes(root, asyncio.Event())
    watcher = LocalFileWatch({AGENT: workspace})
    ended = asyncio.Event()

    async def follow(
        agent: UUID,
        targets: Sequence[WatchTarget],
        changed: Callable[[int], None],
        stop: asyncio.Event,
    ) -> None:
        await watcher.follow(agent, targets, changed, stop)
        ended.set()

    async def resolve(alias: int) -> UUID | None:
        del alias
        return AGENT

    def idle(_agent: UUID, _conn: Connection, _runner: Runner) -> RunStateFrame:
        return RunStateFrame(run_status="idle")

    conversation = LocalConversation(writes, ConversationStreams(), resolve, idle, follow)
    watch = (HostFileTarget(path="report.md"), WatchedDocument(document="to-user"))
    async with conversation.open_local(AGENT, after_rev=0, watch=watch) as frames:
        await _heard(frames, 0, 1)  # the watch stands
        draft = workspace / "report.md.tmp"
        _ = draft.write_text("second")
        _ = draft.replace(report)
        await _heard(frames, 0)
        report.unlink()
        await _heard(frames, 0)
        _ = report.write_text("third")
        await _heard(frames, 0)
        _ = (workspace / "to_user.md").write_text("# Ready")
        await _heard(frames, 1)
        assert not ended.is_set()
    assert ended.is_set()
