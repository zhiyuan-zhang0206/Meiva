import json
from asyncio import Event, create_task
from pathlib import Path

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.live_cursor import TimelineCursor
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from base.agents.incarnation.prior_messages import install_prior_chat_schema
from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.tests.ids import AGENT
from base.lm.harness import AssistantText
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
    read_timeline_entries,
)
from services.agent_runner.agent_host.invocation.host_turn import (
    HostTurnExecutor,
)
from services.agent_runner.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from services.agent_runner.agent_host.invocation.host_turn_store import write_work_step
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.work_steps import ProviderWorkSteps

from ...config import ManagedBirthFacts
from ...interactions.timeline_turn import render_timeline_entry, timeline_sender_lookup
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat


async def test_scoped_browser_timeline_paginates_work_bytes_without_losing_turns(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    work_payloads = ("small", "x" * (640 << 10), "\u754c" * 80_000, "x" * (64 << 10))

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        inbox = turn.inbound.receipt.inbox_id
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            assert write_work_step(
                conn,
                inbox,
                TimelineItem(item_id="work", kind="code_output", payload=work_payloads[inbox - 1]),
            )
        return fixed_reply(f"completed-{inbox}")

    turns = HostTurnExecutor(writes, execute, fixed_now)
    for inbox in range(1, len(work_payloads) + 1):
        assert submit_chat(writes, f"input {inbox}") == inbox
        assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        install_prior_chat_schema(conn)
        _ = conn.execute(
            "INSERT INTO host_prior_chat_messages "
            "(agent, position, id, role, content, created_at) "
            "VALUES (?, 1, ?, 'user', 'original archive', ?)",
            (str(AGENT), "1" * 64, fixed_now().isoformat()),
        )
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("operator:fixture"),
        projection=ProjectionReader(writes, now=fixed_now),
    )

    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])
    cursor: JsonValue = None
    for inbox in (4, 3, 2, 1):
        request: dict[str, object] = {
            "agent": str(AGENT),
            "order": "desc",
            "limit": 32,
            "before": cursor,
            "before_prior_id": "latest",
        }
        status, raw, _ = await routes.apply_operator(
            "timeline", AGENT, json.dumps(request).encode(), lambda _state: None
        )
        assert status == 200
        page = objects.validate_json(raw)
        (entry,) = rows.validate_python(page["entries"])
        assert entry["inbox_id"] == inbox
        (work,) = rows.validate_python(entry["work_items"])
        assert work["payload"] == work_payloads[inbox - 1]
        next_cursor = page["next_cursor"]
        if inbox > 1:
            assert next_cursor == TimelineCursor(2 * inbox - 1).encode()
            assert "prior_messages" not in page
            cursor = next_cursor
        else:
            (prior,) = rows.validate_python(page["prior_messages"])
            assert next_cursor is None and prior["content"] == "original archive"

    _, raw, _ = await routes.read_timeline(json.dumps({"agent": str(AGENT)}).encode())
    assert [
        entry["inbox_id"] for entry in rows.validate_python(objects.validate_json(raw)["entries"])
    ] == [
        1,
        2,
        3,
        4,
    ]


async def test_scoped_timeline_reconnect_recovers_completed_progress_until_settlement(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox = submit_chat(writes, "Start")
    recorded = Event()
    finish = Event()

    async def publish(step: TimelineItem) -> None:
        with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
            assert write_work_step(conn, inbox, step)

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        work = ProviderWorkSteps(publish, clock=fixed_now)
        for block, text, proven in (
            ("progress", "MEIVA_DISPLAY_TO_USER\nWorking on it.", True),
            ("note", "MEIVA_HIDE_FROM_USER\nPrivate note", False),
            ("unknown", "Unmarked", True),
            ("malformed", "MEIVA_DISPLAY_TO_USERish", True),
            ("unproven", "MEIVA_DISPLAY_TO_USER\nUnproven", False),
        ):
            await work.observe(
                AssistantText("turn", text, block=block),
                ("turn", 0),
                admitted=True,
                reply_proven=proven,
            )
        recorded.set()
        _ = await finish.wait()
        return fixed_reply("completed")

    class _Evidence:
        def read_reply(self, query: ProjectedTurnQuery) -> str | None:
            del query
            return "Working on it.\n\nDone."

        def read_work(
            self, query: ProjectedTurnQuery
        ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
            del query
            return None

        def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
            return None

    reader = ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _Evidence(),
        now=fixed_now,
    )
    turns = HostTurnExecutor(writes, execute, fixed_now)
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("operator:fixture"),
        projection=reader,
    )
    request = json.dumps({"agent": str(AGENT), "order": "desc"}).encode()
    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])

    async def read_entry() -> dict[str, JsonValue]:
        status, raw, _ = await routes.apply_operator(
            "timeline", AGENT, request, lambda _state: None
        )
        assert status == 200
        (entry,) = rows.validate_python(objects.validate_json(raw)["entries"])
        return entry

    active = create_task(turns.run_next(AGENT))
    _ = await recorded.wait()
    try:
        for _ in range(2):
            current = await read_entry()
            assert current["status"] == "running" and current["reply"] is None
            assert [
                (item["payload"], item["user_facing"])
                for item in rows.validate_python(current["work_items"])
            ] == [("Working on it.", True), ("Private note", False)]
    finally:
        finish.set()
        _ = await active

    settled = await read_entry()
    assert settled["status"] == "completed" and settled["reply"] == "Working on it.\n\nDone."
    (note,) = rows.validate_python(settled["work_items"])
    assert note["payload"] == "Private note" and note["user_facing"] is False


@pytest.mark.parametrize("label", ["Gateway Sessions", None])
async def test_timeline_wire_resolves_queued_agent_sender(
    tmp_path: Path, label: str | None
) -> None:
    writes = fixture_host(tmp_path)
    sender = OriginPrincipal(f"agent:{AGENT}")

    async def execute(_turn: HostTurnInput) -> HostTurnResult:
        raise AssertionError("queued sender metadata should not execute the turn")

    _ = writes.accept(
        InboundRequest(AGENT, sender, OperationKey("agent-message:fixture"), "chat", "Hello")
    )
    reader = ProjectionReader(writes, now=fixed_now)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        (entry,) = read_timeline_entries(
            conn, AGENT, cursor=None, descending=False, limit=1, may_replay_work=False
        )
    assert isinstance(entry, ProjectedTimelineEntry)
    lookup = timeline_sender_lookup(
        {AGENT: label}.get,
        {AGENT: ManagedBirthFacts(receipt="a" * 64, label=label, alias=9934)},
        None,
        None,
    )
    rendered = await render_timeline_entry(
        reader, AGENT, entry, OriginPrincipal("operator:fixture"), None, sender_lookup=lookup
    )
    assert rendered["status"] == "received"
    assert rendered["input_origin"] == sender.value
    assert rendered["input_sender_alias"] == "9934"
    assert rendered.get("input_sender_label") == label
