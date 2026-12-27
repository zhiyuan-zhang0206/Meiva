"""An open page learns from its stream alone that a question or the steps changed."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from sqlite3 import Connection
from threading import Lock
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.ask import parse_ask_items
from base.api_contracts.conversation.timeline_v4 import (
    ItemUpsertFrame,
    QuestionsStepsFrame,
    RunStateFrame,
    TimelineItemStatus,
    TimelineStreamFrame,
)
from base.api_contracts.conversation.user_delivery import StepItemIn
from base.api_contracts.runtime_event import ImageDimensions
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    RecordedTurns,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.file_routes import (
    LocalFileWatch,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.routes import LocalRoutes
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.conversation import (
    LocalConversation,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.live_chat import (
    ConversationStreams,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.deploy_tools.composition.tests.host.birth_fixture import capability_bridge
from meiva_meta_harness.domain.inbox.host_write import OriginPrincipal
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.domain.timeline.mapping import publication_item_write
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.to_user.markdown_images import MarkdownImageCache

_T0 = datetime(2026, 12, 23, tzinfo=UTC)
_FRAME: TypeAdapter[TimelineStreamFrame] = TypeAdapter(TimelineStreamFrame)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(home: Path) -> HostLocalWrites:
    (home / str(AGENT)).mkdir(parents=True)
    node = HostLocalNode(
        home, home / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: True, _NoWake())
    writes.activate(AGENT)
    record_hosted(writes.node.host_db, AGENT)
    return writes


async def _next(frames: AsyncIterator[bytes]) -> tuple[list[int], datetime | None]:
    """The open questions and the time of the steps in the next frame that names them."""
    async with asyncio.timeout(5):
        async for raw in frames:
            if raw.startswith(b":"):
                continue
            frame = _FRAME.validate_json(raw.split(b"data: ", 1)[1])
            if isinstance(frame, QuestionsStepsFrame):
                return frame.open_question_ids, frame.steps_updated_at
    raise AssertionError("The stream closed before the questions or the steps changed")


async def test_an_open_page_follows_questions_and_steps_and_catches_up_on_reconnect(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    writes = _writes(home / "host")
    seconds, streams = count(1), ConversationStreams()

    def clock() -> datetime:
        return _T0 + timedelta(seconds=next(seconds))

    bridge = capability_bridge(
        state_dir=home / "state",
        local_node="mini",
        writes=writes,
        provider_roster={AGENT: Harness.CLAUDE_CODE},
        turns=RecordedTurns(),
        clock=clock,
        allocate_uuid=lambda: UUID(int=1),
    )
    bridge.notify = streams.changed
    agent_calls = bridge.capabilities
    page = LocalRoutes(
        writes,
        RecordedTurns(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal(f"user:{CLUSTER}"),
        questions=HostQuestions(writes, clock),
        watch=streams,
    ).build(None)

    async def resolve(alias: int) -> UUID | None:
        del alias
        return AGENT

    def idle(_agent: UUID, _conn: Connection, _runner: Runner) -> RunStateFrame:
        return RunStateFrame(run_status="idle")

    conversation = LocalConversation(writes, streams, resolve, idle, LocalFileWatch({}).follow)

    async def ask(title: str) -> int:
        [question] = await agent_calls.ask_user(AGENT, parse_ask_items([{"title": title}]), title)
        return question

    async with conversation.open_local(AGENT, after_rev=0) as frames:
        assert await _next(frames) == ([], None)
        first = await ask("First?")
        assert await _next(frames) == ([first], None)
        second = await ask("Second?")
        assert await _next(frames) == ([first, second], None)
        await agent_calls.close_user_question(AGENT, first)
        assert await _next(frames) == ([second], None)
        steps = await agent_calls.apply_steps(
            AGENT, [StepItemIn(title="Look", status="in_progress")], "Find it"
        )
        assert steps.updated_at is not None
        assert await _next(frames) == ([second], steps.updated_at)
        answer = {"expected_ids": [second], "results": [{"id": second}]}
        status, raw, _ = await page["POST", "/host-local/answer_questions"](
            canonical_json(
                {
                    "agent": str(AGENT),
                    "operation_key": "node-send-v2:00000000-0000-4000-8000-00000000f01f",
                    "answers": answer,
                }
            )
        )
        assert status == 200, raw
        assert await _next(frames) == ([], steps.updated_at)

    # Nobody listens now. The next stream tells what happened meanwhile before anything else.
    third = await ask("Third?")
    _ = await agent_calls.apply_steps(AGENT, [], None)
    async with conversation.open_local(AGENT, after_rev=0) as frames:
        assert await _next(frames) == ([third], None)


async def test_local_conversation_replay_enriches_markdown_image_dimensions(
    tmp_path: Path,
) -> None:
    home = tmp_path.resolve()
    workspace = home / "ws"
    workspace.mkdir()
    _ = (workspace / "plot.svg").write_text(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 320 200"></svg>',
        encoding="utf-8",
    )
    writes = _writes(home / "host")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = TimelineStoreV4().append_item(
            conn,
            publication_item_write(
                item_id="pub:img-1",
                source_key="img-1",
                content="Look ![plot](./plot.svg)",
                created_at=_T0,
                status=TimelineItemStatus.COMPLETED,
            ),
        )

    async def resolve(alias: int) -> UUID | None:
        del alias
        return AGENT

    def idle(_agent: UUID, _conn: Connection, _runner: Runner) -> RunStateFrame:
        return RunStateFrame(run_status="idle")

    cache = MarkdownImageCache()
    conversation = LocalConversation(
        writes,
        ConversationStreams(),
        resolve,
        idle,
        LocalFileWatch({}).follow,
        workspaces={AGENT: workspace},
        image_cache=cache,
    )
    async with conversation.open_local(AGENT, after_rev=0) as frames:
        raw = await asyncio.wait_for(anext(frames), timeout=5)
        data = next(
            line.removeprefix("data: ")
            for line in raw.decode().splitlines()
            if line.startswith("data: ")
        )
        frame = _FRAME.validate_json(data)
    assert isinstance(frame, ItemUpsertFrame)
    assert frame.item.meta.markdown_image_dimensions == {
        "./plot.svg": ImageDimensions(width=320, height=200)
    }
