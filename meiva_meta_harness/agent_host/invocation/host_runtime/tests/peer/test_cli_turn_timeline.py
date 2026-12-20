"""Autonomous turns use the same projected publication sequence as inbox turns."""

import json
import os
from dataclasses import replace
from pathlib import Path
from sqlite3 import IntegrityError
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_cursor import AttachedCursor, TimelineCursor
from base.api_contracts.conversation.live_timeline import (
    LiveCliTurn,
    LiveTimelineEntry,
    LiveTimelinePage,
)
from base.api_contracts.external_bridge.wire import (
    BridgeBinding,
    BridgeEvent,
    BridgeProjection,
    BridgeProjectionReset,
)
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.runtime_event import MAX_SEQ
from base.host.boundary.untyped import object_of
from meiva_meta_harness.agent_host.invocation.external.host_projection_reads import ProjectionReader
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalWrites, HostScopeCheck
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.projection import (
    apply_projection,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_chat_view,
)
from meiva_meta_harness.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from meiva_meta_harness.agent_host.invocation.provider.usage_record import HostUsageRow
from meiva_meta_harness.agent_host.invocation.settlement.delivery_projection import (
    RecordProfile,
    write_projection,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    read_projected_turn_for_publication,
    read_projected_turn_inputs,
)
from meiva_meta_harness.cluster.authority.peer_contract.tests.ids import AGENT
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.sqlite_store import read_inbound_fact
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import latest_publication_id

from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
WEB_FIXTURE = (
    Path(__file__).resolve().parents[6]
    / "ui/web/src/app/live-conversation/fixtures/live-timeline-cli-turns.json"
)
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
# A peer agent with no legacy number: the roster row #10129 broke on, as a timeline sender.
PEER = UUID("0190a000-0000-7484-873b-dc20576b7fed")


def _peer_says(writes: HostLocalWrites, content: str) -> int:
    origin = OriginPrincipal(f"agent:{PEER}")
    key = OperationKey(f"node-send-v2:{UUID(int=len(content), version=4)}")
    return writes.accept(InboundRequest(AGENT, origin, key, "chat", content)).receipt.inbox_id


def _observation(name: str, key: str | None = None) -> TurnObservation:
    return TurnObservation(
        ProjectedTurnResult(
            harness="claude_code", session_id="test-session", provider_turn_id=name
        ),
        ProjectedTurnStatus.COMPLETED,
        () if key is None else (key,),
        origin="harness" if key is None else "input",
        started_at=fixed_now().isoformat(),
        ended_at=fixed_now().isoformat(),
    )


def _commit_inbox(writes: HostLocalWrites, inbox_id: int) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        fact = read_inbound_fact(conn, AGENT, inbox_id)
        assert fact is not None
        short = len(fact.content) < 255
        identity = fact.content if short else f"inbox-{inbox_id}"
        _ = write_projection(
            conn,
            _observation(identity, fact.receipt.inbox_operation_id),
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            has_reply=short,
        )


def _cli_turn(writes: HostLocalWrites, name: str) -> int:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        stored = write_projection(
            conn,
            _observation(name),
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            has_reply=True,
        )
        assert stored is not None and stored.publication_id is not None
        return stored.publication_id


def _attach_home(writes: HostLocalWrites, *, record_free: bool = False) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        if record_free:
            _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
        else:
            _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")


def _stage_native_projection(writes: HostLocalWrites, binding: BridgeBinding) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_projection(
            conn,
            binding,
            BridgeEvent(
                binding_id=binding.binding_id,
                generation=binding.generation,
                event_id="first",
                seq=1,
                payload=BridgeProjection(
                    provider_turn_id="turn",
                    provider_item_id="first",
                    position=1,
                    item=TimelineItem(
                        item_id="first",
                        kind="inbound_chat",
                        payload="Native input",
                        created_at=fixed_now().isoformat(),
                    ),
                ),
            ),
        )


class _Evidence:
    def read_reply(self, query: ProjectedTurnQuery) -> str | None:
        turn = query.turn  # type: ignore[attr-defined]
        return f"answer {turn.result.provider_turn_id}"

    def read_work(
        self, query: ProjectedTurnQuery
    ) -> tuple[str | None, tuple[TimelineItem, ...]] | None:
        del query
        return None

    def read_input_timestamp(self, query: ProjectedTurnQuery) -> str | None:
        del query
        return None


def _projection(writes: HostLocalWrites) -> ProjectionReader:
    return ProjectionReader(
        writes,
        evidence=lambda _agent, _conn: _Evidence(),
        now=fixed_now,
    )


class _IdleDelivery:
    def running_turn_id(self, agent: UUID) -> str | None:
        return None

    def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError("Timeline reads never queue controls")

    def request_cancel(
        self, agent: UUID, *, turn_id: str, authorize: HostScopeCheck | None = None
    ) -> bool:
        raise AssertionError("Timeline reads never interrupt sessions")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        raise AssertionError("Timeline reads resolve the stored publication")


async def _host(tmp_path: Path) -> tuple[HostLocalWrites, LocalRoutes]:
    writes = fixture_host(tmp_path)
    routes = LocalRoutes(
        writes,
        _IdleDelivery(),
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("o:f"),
        sender_lookup=lambda sender: ("Peer" if sender == PEER else None, None),
        projection=_projection(writes),
    )
    return writes, routes


async def _response(
    routes: LocalRoutes, limit: int = 2, **query: object
) -> tuple[int, dict[str, JsonValue]]:
    body = json.dumps({"agent": str(AGENT), "limit": limit, **query})
    status, raw, _ = await routes.apply_user("timeline", AGENT, body.encode(), lambda _state: None)
    return status, _OBJECT.validate_json(raw)


async def _page(routes: LocalRoutes, limit: int = 2, **query: object) -> dict[str, JsonValue]:
    status, page = await _response(routes, limit, **query)
    assert status == 200, page
    return page


def _entries(page: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(page["entries"])


def _names(page: dict[str, JsonValue]) -> list[str]:
    names: list[str] = []
    for entry in _entries(page):
        if entry.get("entry_kind") == "cli_turn":
            names.append(str(entry["reply"]))
        else:
            names.append(str(entry["input"]))
    return names


def _keys(page: dict[str, JsonValue]) -> list[str]:
    return [str(entry["timeline_key"]) for entry in _entries(page)]


def _sequences(page: dict[str, JsonValue]) -> list[str]:
    return [str(entry["timeline_seq"]) for entry in _entries(page)]


def _assert_page_rows(page: dict[str, JsonValue]) -> None:
    for row in _entries(page):
        _ = LiveTimelinePage.model_validate_json(
            json.dumps({"entries": [row], "next_cursor": None})
        )
        if row.get("entry_kind") == "cli_turn":
            _ = LiveCliTurn.model_validate_json(json.dumps(row))
            assert "inbox_id" not in row
        else:
            _ = LiveTimelineEntry.model_validate_json(json.dumps(row))


async def _walk_pages(
    routes: LocalRoutes, limit: int, *, order: str
) -> tuple[list[str], list[str], list[str]]:
    names: list[str] = []
    keys: list[str] = []
    sequences: list[str] = []
    cursor: JsonValue = None
    cursor_field = "after" if order == "asc" else "before"
    while True:
        query: dict[str, object] = {"order": order}
        if order == "desc":
            query["before_prior_id"] = "latest"
        if cursor is not None:
            query[cursor_field] = cursor
        page = await _page(routes, limit, **query)
        _assert_page_rows(page)
        names.extend(_names(page))
        keys.extend(_keys(page))
        sequences.extend(_sequences(page))
        next_cursor = page["next_cursor"]
        if next_cursor is None:
            break
        assert isinstance(next_cursor, str) and next_cursor.startswith("seq1:")
        cursor = next_cursor
    return names, keys, sequences


async def _timeline(tmp_path: Path) -> LocalRoutes:
    """Real producer state: CLI turns before any input, after a row, and after the newest row.

    Row two comes from a peer agent that has a label and no number.
    """
    writes, routes = await _host(tmp_path)
    _ = _cli_turn(writes, "before any input")
    for name in ("one", "two", "three"):
        inbox_id = _peer_says(writes, name) if name == "two" else submit_chat(writes, name)
        _commit_inbox(writes, inbox_id)
        if name != "two":
            _ = _cli_turn(writes, f"after {name}")
    return routes


_EXPECTED = [
    "answer before any input",
    "one",
    "answer after one",
    "two",
    "three",
    "answer after three",
]


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_each_cli_turn_is_top_level_with_stable_keys_in_both_directions(
    tmp_path: Path, limit: int
) -> None:
    routes = await _timeline(tmp_path)
    descending_names, descending_keys, descending_seqs = await _walk_pages(
        routes, limit, order="desc"
    )
    ascending_names, ascending_keys, ascending_seqs = await _walk_pages(routes, limit, order="asc")

    assert ascending_names == _EXPECTED
    assert descending_names == _EXPECTED[::-1]
    assert ascending_keys == [
        "reply:1",
        "inbox:1",
        "reply:3",
        "inbox:2",
        "inbox:3",
        "reply:6",
    ]
    assert descending_keys == ascending_keys[::-1]
    assert len(set(ascending_keys)) == len(ascending_keys)
    assert ascending_seqs == ["1", "2", "4", "5", "7", "9"]
    assert descending_seqs == ascending_seqs[::-1]


async def test_multiple_cli_turns_after_one_row_are_ordered_by_publication(tmp_path: Path) -> None:
    writes, routes = await _host(tmp_path)
    _commit_inbox(writes, submit_chat(writes, "one"))
    first = _cli_turn(writes, "first")
    second = _cli_turn(writes, "second")
    _commit_inbox(writes, submit_chat(writes, "two"))

    asc = await _page(routes, 10, order="asc")
    assert _names(asc) == ["one", "answer first", "answer second", "two"]
    assert _keys(asc) == [
        "inbox:1",
        f"reply:{first}",
        f"reply:{second}",
        "inbox:2",
    ]
    desc = await _page(routes, 10, order="desc", before_prior_id="latest")
    assert _names(desc) == ["two", "answer second", "answer first", "one"]


async def test_a_cli_turn_before_every_inbox_row_sorts_first(tmp_path: Path) -> None:
    writes, routes = await _host(tmp_path)
    publication = _cli_turn(writes, "before every row")
    _commit_inbox(writes, submit_chat(writes, "one"))

    asc = await _page(routes, 10, order="asc")
    assert _keys(asc)[0] == f"reply:{publication}"
    assert _keys(asc) == [f"reply:{publication}", "inbox:1"]
    desc = await _page(routes, 10, order="desc", before_prior_id="latest")
    assert _names(desc) == ["one", "answer before every row"]
    assert desc["next_cursor"] is None


async def test_a_byte_cut_resumes_after_the_last_accepted_row_even_if_it_is_a_cli_turn(
    tmp_path: Path,
) -> None:
    writes, routes = await _host(tmp_path)
    _commit_inbox(writes, submit_chat(writes, "a" * (600 << 10)))
    publication = _cli_turn(writes, "newer")
    cli_key = f"reply:{publication}"

    first = await _page(
        routes, 32, order="desc", before=TimelineCursor(3).encode(), before_prior_id="latest"
    )
    assert _keys(first) == [cli_key]
    assert first["next_cursor"] == TimelineCursor(2).encode()
    (cli_row,) = _entries(first)
    assert cli_row["entry_kind"] == "cli_turn" and cli_row["reply"] == "answer newer"

    second = await _page(
        routes,
        32,
        order="desc",
        before=first["next_cursor"],
        before_prior_id="latest",
    )
    assert _keys(second) == ["inbox:1"]
    assert second["next_cursor"] is None
    (inbox_row,) = _entries(second)
    assert inbox_row["inbox_id"] == 1
    assert len(str(inbox_row["input"])) == 600 << 10


@pytest.mark.parametrize(
    ("query", "status", "code"),
    [
        ({"order": "desc", "before": "nonsense"}, 400, None),
        ({"order": "desc", "before": "seq1:1:0:1"}, 400, None),
        ({"order": "desc", "before": f"seq1:{MAX_SEQ + 1}"}, 400, None),
        ({"order": "asc", "after": "seq1:1:extra"}, 400, None),
        ({"order": "desc", "before": "seq1:1", "after": "seq1:1"}, 400, None),
        ({"order": "asc", "before": "seq1:1"}, 400, None),
        ({"order": "desc", "after": "seq1:1"}, 400, None),
        (
            {
                "order": "desc",
                "before": AttachedCursor("record-free", "", 0, 0, 0).encode(),
            },
            409,
            "attached_cursor_stale",
        ),
    ],
)
async def test_malformed_wrong_direction_and_foreign_cursors_are_rejected(
    tmp_path: Path, query: dict[str, JsonValue], status: int, code: str | None
) -> None:
    routes = await _timeline(tmp_path)
    actual, page = await _response(routes, 2, **query)
    assert actual == status, page
    if code is not None:
        assert page.get("code") == code


@pytest.mark.parametrize("record_free", [False, True])
async def test_managed_cursor_on_attached_home_is_rejected(
    tmp_path: Path, record_free: bool
) -> None:
    writes, routes = await _host(tmp_path)
    _attach_home(writes, record_free=record_free)
    status, page = await _response(
        routes,
        2,
        order="desc",
        before=TimelineCursor(1).encode(),
    )
    assert status == 400
    assert page == {"error": "invalid request values"}


@pytest.mark.parametrize(
    "before",
    ["attached:", "attached:bad", "attached:a:s:0:0:0", "attached:" + "a" * 300],
)
async def test_malformed_attached_cursor_is_rejected(tmp_path: Path, before: str) -> None:
    writes, routes = await _host(tmp_path)
    _attach_home(writes)
    status, _page_body = await _response(routes, 2, order="desc", before=before)
    assert status == 400


async def test_attached_route_rejects_reset_projection_and_replaced_binding_cursors(
    tmp_path: Path,
) -> None:
    writes, routes = await _host(tmp_path)
    _attach_home(writes)
    binding = BridgeBinding(
        agent_uuid=AGENT,
        binding_id="a" * 32,
        generation=1,
        provider="antigravity",
        native_session_id="fixture-cascade",
    )

    def active_binding(_agent: UUID) -> BridgeBinding:
        return binding

    routes = replace(routes, active_bridge_binding=active_binding)
    _stage_native_projection(writes, binding)
    _ = submit_chat(writes, "first")
    _ = submit_chat(writes, "second")

    first = await _page(routes, 1, order="desc", before_prior_id="latest")
    cursor = first["next_cursor"]
    assert isinstance(cursor, str) and AttachedCursor.decode(cursor).upper == 1

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_projection(
            conn,
            binding,
            BridgeEvent(
                binding_id=binding.binding_id,
                generation=binding.generation,
                event_id="reset",
                seq=2,
                payload=BridgeProjectionReset(),
            ),
        )
    status, page = await _response(routes, 1, order="desc", before=cursor, before_prior_id="latest")
    assert (status, page.get("code")) == (409, "attached_cursor_stale")

    fresh = await _page(routes, 1, order="desc", before_prior_id="latest")
    fresh_cursor = fresh["next_cursor"]
    assert isinstance(fresh_cursor, str) and fresh_cursor.startswith("attached:")
    binding = binding.model_copy(update={"binding_id": "b" * 32, "generation": 2})
    status, page = await _response(
        routes, 1, order="desc", before=fresh_cursor, before_prior_id="latest"
    )
    assert (status, page.get("code")) == (409, "attached_cursor_stale")


async def test_attached_first_page_without_native_projection_pages_through_rows(
    tmp_path: Path,
) -> None:
    writes, routes = await _host(tmp_path)
    _attach_home(writes)
    for index in range(4):
        _ = submit_chat(writes, f"row-{index}")

    first = await _page(routes, 2, order="desc", before_prior_id="latest")
    assert _names(first) == ["row-3", "row-2"]
    cursor = first["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("attached:")
    parsed = AttachedCursor.decode(cursor)
    assert (parsed.upper, parsed.native, parsed.signature) == (0, 0, "")
    names = _names(first)
    while cursor is not None:
        older = await _page(routes, 2, order="desc", before=cursor, before_prior_id="latest")
        names.extend(_names(older))
        cursor = older["next_cursor"]
        if cursor is not None:
            assert _entries(older), "a returned cursor always accompanies a row"
    assert names == ["row-3", "row-2", "row-1", "row-0"]


async def test_stored_sequence_orders_cli_turn_rows(tmp_path: Path) -> None:
    writes, _routes = await _host(tmp_path)
    publication = _cli_turn(writes, "only")
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        match object_of(
            conn.execute(
                "SELECT seq FROM agent_timeline_row WHERE publication_id = ?", (publication,)
            ).fetchone
        ):
            case (int() as seq,):
                pass
            case _:
                raise ValueError("CLI turn has no stored timeline sequence")
        turn = read_projected_turn_for_publication(conn, publication)
        assert turn is not None and turn.origin == "harness"
        assert read_projected_turn_inputs(conn, turn.turn_key) == ()
        assert seq >= 1


async def test_a_cli_turn_sorts_by_write_time_after_a_pending_inbox_row(tmp_path: Path) -> None:
    writes, routes = await _host(tmp_path)
    _commit_inbox(writes, submit_chat(writes, "done"))
    _ = submit_chat(writes, "pending")
    _ = _cli_turn(writes, "answer after pending")

    asc = await _page(routes, 10, order="asc")
    assert _names(asc) == ["done", "pending", "answer answer after pending"]
    assert _sequences(asc) == ["1", "3", "4"]
    desc = await _page(routes, 10, order="desc", before_prior_id="latest")
    assert _names(desc) == ["answer answer after pending", "pending", "done"]


def _without_wall_clock(page: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The page with the accept time of its inputs, the one wall-clock field, pinned."""
    entries = [
        entry
        if entry.get("entry_kind") == "cli_turn"
        else {**entry, "input_created_at": fixed_now().isoformat()}
        for entry in _ROWS.validate_python(page["entries"])
    ]
    return {**page, "entries": list[JsonValue](entries)}


async def test_the_web_fixture_is_the_real_producer_output_and_keeps_its_contract(
    tmp_path: Path,
) -> None:
    routes = await _timeline(tmp_path)
    pages: list[dict[str, JsonValue]] = []
    cursor: JsonValue = None
    while True:
        query: dict[str, object] = {"order": "desc"}
        if cursor is not None:
            query["before"] = cursor
        page = await _page(routes, 2, **query)
        _ = LiveTimelinePage.model_validate_json(json.dumps(page))
        pages.append(_without_wall_clock(page))
        if (cursor := page["next_cursor"]) is None:
            break
    produced = json.dumps({"pages": pages}, indent=2, sort_keys=True) + "\n"
    if os.environ.get("MEIVA_WRITE_WEB_FIXTURES") == "1":
        _ = WEB_FIXTURE.write_text(produced)
    assert WEB_FIXTURE.read_text() == produced, (
        "regenerate with MEIVA_WRITE_WEB_FIXTURES=1 and this test"
    )


async def test_a_cli_turn_is_unread_and_the_last_message(tmp_path: Path) -> None:
    writes, _ = await _host(tmp_path)
    _commit_inbox(writes, submit_chat(writes, "one"))
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        seen = read_chat_view(conn, born_displayed=True).seen_seq
    _ = _cli_turn(writes, "later")

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        view = read_chat_view(conn, born_displayed=True)
    assert view.unread and view.seen_seq == seen
    latest = await _projection(writes).read_latest_reply(AGENT, authorize=lambda _state: None)
    assert latest == "answer later"


def _call(call_id: str, *, calls: int = 1) -> HostUsageRow:
    return HostUsageRow(
        call_id, 0, fixed_now(), "subscription", "m", calls, 10, 5, 0, None, 0, 0, 0, None, False
    )


def _ledger(writes: HostLocalWrites) -> list[tuple[object, ...]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return list(conn.execute("SELECT call_id, turn_inbox_id FROM host_llm_usage_ledger"))


async def test_a_harness_turn_and_its_usage_are_one_write(tmp_path: Path) -> None:
    writes, _ = await _host(tmp_path)
    first = submit_chat(writes, "one")
    _commit_inbox(writes, first)
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        published = latest_publication_id(conn)
    with (
        pytest.raises(IntegrityError),
        writes.local_turn_transaction(AGENT, write=True) as (conn, _),
    ):
        _ = write_projection(
            conn,
            _observation("lost"),
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            has_reply=True,
            usage_rows=(_call("x", calls=0),),
        )
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert latest_publication_id(conn) == published
        assert conn.execute(
            "SELECT COUNT(*) FROM host_projected_turns WHERE origin = 'harness'"
        ).fetchone() == (0,)

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = write_projection(
            conn,
            _observation("kept"),
            profile=RecordProfile("claude_code"),
            now=fixed_now(),
            has_reply=True,
            usage_rows=(_call("y"),),
        )
    assert _ledger(writes) == [("y", 0)]
