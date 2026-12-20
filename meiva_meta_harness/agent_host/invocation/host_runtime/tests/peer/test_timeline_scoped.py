import json
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_cursor import TimelineCursor
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness import AssistantText
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import (
    ProjectedTimelineEntry,
    ProjectionReader,
    read_timeline_entries,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.provider.work_steps import ProviderWorkSteps
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact

from ...config import ManagedBirthFacts
from ...interactions.timeline_turn import render_timeline_entry, timeline_sender_lookup
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixture_host, submit_chat


class _ReadOnlyDelivery:
    def running_turn_id(self, agent: UUID) -> str | None:
        return None

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError("Reading a timeline cannot queue compaction")

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        raise AssertionError("Reading a timeline cannot cancel a turn")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        return None


def _record_work(writes: HostLocalWrites, inbox_id: int, items: tuple[TimelineItem, ...]) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
        assert fact is not None
        observation = TurnObservation(
            ProjectedTurnResult(
                harness="claude_code",
                session_id="test-session",
                provider_turn_id=f"turn-{inbox_id}",
            ),
            ProjectedTurnStatus.COMPLETED,
            (fact.receipt.inbox_operation_id,),
        )
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            work_steps=items,
            has_reply=True,
        )


async def test_scoped_browser_timeline_paginates_work_bytes_without_losing_turns(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    work_payloads = ("small", "x" * (640 << 10), "\u754c" * 80_000, "x" * (64 << 10))

    for inbox, payload in enumerate(work_payloads, 1):
        assert submit_chat(writes, f"input {inbox}") == inbox
        _record_work(
            writes, inbox, (TimelineItem(item_id="work", kind="code_output", payload=payload),)
        )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "INSERT INTO host_prior_chat_messages "
            "(agent, position, id, role, content, created_at) "
            "VALUES (?, 1, ?, 'user', 'original archive', ?)",
            (str(AGENT), "1" * 64, fixed_now().isoformat()),
        )
    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("user:fixture"),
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
        status, raw, _ = await routes.apply_user(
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


async def test_scoped_head_includes_the_foreground_turn_of_a_steer(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    oldest, root, steer, queued = (
        submit_chat(writes, content) for content in ("old", "foreground", "steer", "queued")
    )
    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(
            writes, now=fixed_now, running_inputs=lambda _agent: (root, steer)
        ),
    )
    request: dict[str, object] = {
        "agent": str(AGENT),
        "order": "desc",
        "limit": 1,
        "before_prior_id": "latest",
    }

    async def page(query: dict[str, object]) -> dict[str, JsonValue]:
        status, raw, _ = await routes.apply_user(
            "timeline", AGENT, json.dumps(query).encode(), lambda _state: None
        )
        assert status == 200
        return TypeAdapter(dict[str, JsonValue]).validate_json(raw)

    head = await page(request)
    rows = TypeAdapter(list[dict[str, JsonValue]])
    assert [row["inbox_id"] for row in rows.validate_python(head["entries"])] == [
        queued,
        steer,
        root,
    ]
    assert rows.validate_python(head["entries"])[1]["foreground_inbox_id"] == root
    assert head["next_cursor"] is not None
    older = await page({**request, "before": head["next_cursor"]})
    assert [row["inbox_id"] for row in rows.validate_python(older["entries"])] == [oldest]
    assert older["next_cursor"] is None


async def test_scoped_timeline_reconnect_recovers_completed_progress_until_settlement(
    tmp_path: Path,
) -> None:
    writes = fixture_host(tmp_path)
    inbox = submit_chat(writes, "Start")
    active: dict[str, TimelineItem] = {}
    pending = {inbox}

    async def publish(step: TimelineItem) -> None:
        active[step.item_id] = step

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
        running_inputs=lambda _agent: tuple(pending),
        running_work=lambda _agent: {inbox: tuple(active.values())},
        now=fixed_now,
    )
    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("user:fixture"),
        projection=reader,
    )
    request = json.dumps({"agent": str(AGENT), "order": "desc"}).encode()
    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])

    async def read_entry() -> dict[str, JsonValue]:
        status, raw, _ = await routes.apply_user("timeline", AGENT, request, lambda _state: None)
        assert status == 200
        (entry,) = rows.validate_python(objects.validate_json(raw)["entries"])
        return entry

    for _ in range(2):
        current = await read_entry()
        assert current["status"] == "running" and current["reply"] is None
        assert [
            (item["payload"], item["user_facing"])
            for item in rows.validate_python(current["work_items"])
        ] == [("Working on it.", True), ("Private note", False)]

    _record_work(writes, inbox, tuple(active.values()))
    pending.clear()
    active.clear()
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
        {AGENT: ManagedBirthFacts(label=label, alias=9934)},
        None,
        None,
    )
    rendered = await render_timeline_entry(
        reader, AGENT, entry, OriginPrincipal("user:fixture"), None, sender_lookup=lookup
    )
    assert rendered["status"] == "received"
    assert rendered["input_origin"] == sender.value
    assert rendered["input_sender_alias"] == "9934"
    assert rendered.get("input_sender_label") == label


def _record_batched_work(
    writes: HostLocalWrites, inbox_ids: tuple[int, ...], items: tuple[TimelineItem, ...]
) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        facts = [read_inbound_fact(conn, AGENT, inbox_id) for inbox_id in inbox_ids]
        assert all(fact is not None for fact in facts)
        keys = tuple(fact.receipt.inbox_operation_id for fact in facts if fact is not None)
        observation = TurnObservation(
            ProjectedTurnResult(
                harness="antigravity",
                session_id="batch-session",
                provider_turn_id="batch-turn",
            ),
            ProjectedTurnStatus.COMPLETED,
            keys,
        )
        _ = write_projection(
            conn,
            observation,
            profile=RecordProfile("antigravity"),
            now=fixed_now(),
            work_steps=items,
            has_reply=True,
        )


@pytest.mark.parametrize("order", ["asc", "desc"])
async def test_batched_projected_turn_attaches_work_items_once_in_both_orders(
    tmp_path: Path, order: str
) -> None:
    writes = fixture_host(tmp_path)
    primary = submit_chat(writes, "primary")
    steer_one = submit_chat(writes, "steer one")
    steer_two = submit_chat(writes, "steer two")
    work = tuple(
        TimelineItem(item_id=f"step-{index}", kind="code_output", payload="x" * 2048)
        for index in range(10)
    )
    _record_batched_work(writes, (primary, steer_one, steer_two), work)
    replay_calls: list[int | None] = []

    class _CountingEvidence:
        def read_reply(self, query: ProjectedTurnQuery) -> str | None:
            del query
            return "batched reply"

        def read_work(
            self, query: ProjectedTurnQuery
        ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
            replay_calls.append(query.inbox_id)
            return "batched reply", work

        def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
            del query
            return None

    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.ANTIGRAVITY},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(
            writes, evidence=lambda _agent, _conn: _CountingEvidence(), now=fixed_now
        ),
    )
    request: dict[str, object] = {"agent": str(AGENT), "order": order, "limit": 32}
    if order == "desc":
        request["before_prior_id"] = "latest"
    status, raw, _ = await routes.apply_user(
        "timeline", AGENT, json.dumps(request).encode(), lambda _state: None
    )
    assert status == 200
    rows = TypeAdapter(list[dict[str, JsonValue]])
    entries = rows.validate_python(TypeAdapter(dict[str, JsonValue]).validate_json(raw)["entries"])
    expected_ids = (
        [primary, steer_one, steer_two] if order == "asc" else [steer_two, steer_one, primary]
    )
    assert [entry["inbox_id"] for entry in entries] == expected_ids
    with_work = [entry for entry in entries if "work_items" in entry]
    assert [entry["inbox_id"] for entry in with_work] == [primary]
    assert len(rows.validate_python(with_work[0]["work_items"])) == len(work)
    assert replay_calls == [primary]
    assert all(entry["reply"] == "batched reply" for entry in entries)
    assert len(raw) < 40_000


async def test_live_batched_turn_attaches_work_items_once_on_primary(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    primary, steer_one, steer_two = (
        submit_chat(writes, text) for text in ("live root", "live steer 1", "live steer 2")
    )
    work = tuple(
        TimelineItem(item_id=f"live-{index}", kind="code_output", payload="y" * 2048)
        for index in range(8)
    )
    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.ANTIGRAVITY},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(
            writes,
            now=fixed_now,
            running_inputs=lambda _agent: (primary, steer_one, steer_two),
            running_work=lambda _agent: {
                primary: work,
                steer_one: work,
                steer_two: work,
            },
        ),
    )
    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])
    for order in ("asc", "desc"):
        request: dict[str, object] = {"agent": str(AGENT), "order": order, "limit": 32}
        if order == "desc":
            request["before_prior_id"] = "latest"
        status, raw, _ = await routes.apply_user(
            "timeline", AGENT, json.dumps(request).encode(), lambda _state: None
        )
        assert status == 200
        entries = rows.validate_python(objects.validate_json(raw)["entries"])
        with_work = [entry for entry in entries if "work_items" in entry]
        assert [entry["inbox_id"] for entry in with_work] == [primary]
        assert len(rows.validate_python(with_work[0]["work_items"])) == len(work)
        for entry in entries:
            if entry["inbox_id"] != primary:
                assert entry["foreground_inbox_id"] == primary
                assert "work_items" not in entry


async def test_head_context_iterations_share_one_byte_budget(tmp_path: Path) -> None:
    writes = fixture_host(tmp_path)
    primary = submit_chat(writes, "root")
    _record_work(
        writes,
        primary,
        (TimelineItem(item_id="big", kind="code_output", payload="z" * (420 << 10)),),
    )
    steer = submit_chat(writes, "s" * (140 << 10))
    routes = LocalRoutes(
        writes,
        _ReadOnlyDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("user:fixture"),
        projection=ProjectionReader(
            writes,
            now=fixed_now,
            running_inputs=lambda _agent: (primary, steer),
        ),
    )
    objects = TypeAdapter(dict[str, JsonValue])
    rows = TypeAdapter(list[dict[str, JsonValue]])

    status, raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        json.dumps(
            {
                "agent": str(AGENT),
                "order": "desc",
                "limit": 1,
                "before_prior_id": "latest",
            }
        ).encode(),
        lambda _state: None,
    )
    assert status == 200
    head = objects.validate_json(raw)
    head_entries = rows.validate_python(head["entries"])
    assert [entry["inbox_id"] for entry in head_entries] == [steer]
    assert head_entries[0]["foreground_inbox_id"] == primary
    assert isinstance(head["next_cursor"], str)

    status, older_raw, _ = await routes.apply_user(
        "timeline",
        AGENT,
        json.dumps(
            {
                "agent": str(AGENT),
                "order": "desc",
                "limit": 1,
                "before": head["next_cursor"],
                "before_prior_id": "latest",
            }
        ).encode(),
        lambda _state: None,
    )
    assert status == 200
    older_entries = rows.validate_python(objects.validate_json(older_raw)["entries"])
    assert [entry["inbox_id"] for entry in older_entries] == [primary]
    assert len(rows.validate_python(older_entries[0]["work_items"])) == 1
