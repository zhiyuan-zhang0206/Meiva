"""CLI-origin turns are top-level live timeline rows under one key and one cursor."""

import json
import os
from pathlib import Path
from sqlite3 import IntegrityError
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.live_cursor import AttachedCursor, TimelineCursor, TimelineKey
from base.agents.history.live_timeline import LiveCliTurn, LiveTimelineEntry, LiveTimelinePage
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.to_user.delivery.sqlite_store import latest_publication_id
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.tests.ids import AGENT
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    read_cli_turns,
    read_cli_turns_page,
    record_cli_turn,
)

from ...peer.chat_view import read_chat_view
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
WEB_FIXTURE = (
    Path(__file__).resolve().parents[7]
    / "ui/web/src/app/live-conversation/fixtures/live-timeline-cli-turns.json"
)
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
# A peer agent with no legacy number: the roster row #10129 broke on, as a timeline sender.
PEER = UUID("018f4a49-52fd-7afd-8291-c1e0ec45a122")


def _peer_says(writes: HostLocalWrites, content: str) -> None:
    origin = OriginPrincipal(f"agent:{PEER}")
    key = OperationKey(f"node-send-v2:{UUID(int=len(content), version=4)}")
    _ = writes.accept(InboundRequest(AGENT, origin, key, "chat", content))


def _legacy_harness_turn(writes: HostLocalWrites, name: str) -> int:
    key = OperationKey(f"legacy-harness:{name}")
    result = writes.accept(
        InboundRequest(AGENT, OriginPrincipal("operator:fixture"), key, "harness_turn", name)
    )
    return result.receipt.inbox_id


def _cli_turn(writes: HostLocalWrites, name: str) -> int:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        assert record_cli_turn(conn, f"cli:{name}", fixed_reply(name), now=fixed_now()) is not None
        return latest_publication_id(conn)


async def _host(tmp_path: Path) -> tuple[HostLocalWrites, HostTurnExecutor, LocalRoutes]:
    writes = fixture_host(tmp_path)

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        return fixed_reply(turn.inbound.content)

    async def reply(_agent: object, result: HostTurnResult) -> str:
        return f"answer {result.provider_turn_id}"

    turns = HostTurnExecutor(writes, execute, fixed_now, resolve_reply=reply)
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("o:f"),
        {},
        0,
        {},
        {},
        sender_lookup=lambda sender: ("Peer" if sender == PEER else None, None),
    )
    return writes, turns, routes


async def _response(
    routes: LocalRoutes, limit: int = 2, **query: object
) -> tuple[int, dict[str, JsonValue]]:
    body = json.dumps({"agent": str(AGENT), "limit": limit, **query})
    status, raw, _ = await routes.apply_operator(
        "timeline", AGENT, body.encode(), lambda _state: None
    )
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
) -> tuple[list[str], list[str]]:
    names: list[str] = []
    keys: list[str] = []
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
        next_cursor = page["next_cursor"]
        if next_cursor is None:
            break
        assert isinstance(next_cursor, str) and next_cursor.startswith("seq1:")
        cursor = next_cursor
    return names, keys


async def _timeline(tmp_path: Path) -> LocalRoutes:
    """Real producer state: CLI turns before any input, after a row, and after the newest row.

    Row two comes from a peer agent that has a label and no number.
    """
    writes, turns, routes = await _host(tmp_path)
    _cli_turn(writes, "before any input")
    for name in ("one", "two", "three"):
        if name == "two":
            _peer_says(writes, name)
        else:
            _ = submit_chat(writes, name)
        assert await turns.run_next(AGENT) is not None
        if name != "two":
            _cli_turn(writes, f"after {name}")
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
    descending_names, descending_keys = await _walk_pages(routes, limit, order="desc")
    ascending_names, ascending_keys = await _walk_pages(routes, limit, order="asc")

    assert ascending_names == _EXPECTED
    assert descending_names == _EXPECTED[::-1]
    assert ascending_keys == [
        "cli:0:1",
        "inbox:1",
        "cli:1:3",
        "inbox:2",
        "inbox:3",
        "cli:3:6",
    ]
    assert descending_keys == ascending_keys[::-1]
    assert len(set(ascending_keys)) == len(ascending_keys)


async def test_multiple_cli_turns_after_one_row_are_ordered_by_publication(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    first = _cli_turn(writes, "first")
    second = _cli_turn(writes, "second")
    _ = submit_chat(writes, "two")
    assert await turns.run_next(AGENT) is not None

    asc = await _page(routes, 10, order="asc")
    assert _names(asc) == ["one", "answer first", "answer second", "two"]
    assert _keys(asc) == [
        "inbox:1",
        f"cli:1:{first}",
        f"cli:1:{second}",
        "inbox:2",
    ]
    desc = await _page(routes, 10, order="desc", before_prior_id="latest")
    assert _names(desc) == ["two", "answer second", "answer first", "one"]


async def test_a_cli_turn_before_every_inbox_row_sorts_first(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    publication = _cli_turn(writes, "before every row")
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None

    asc = await _page(routes, 10, order="asc")
    assert _keys(asc)[0] == TimelineKey.cli_turn(0, publication).wire_key
    assert _keys(asc) == [f"cli:0:{publication}", "inbox:1"]
    desc = await _page(routes, 10, order="desc", before_prior_id="latest")
    assert _names(desc) == ["one", "answer before every row"]
    assert desc["next_cursor"] is None


async def test_hidden_legacy_harness_turns_are_skipped_before_counting(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    hidden_one = _legacy_harness_turn(writes, "hidden one")
    hidden_two = _legacy_harness_turn(writes, "hidden two")
    assert hidden_two > hidden_one > 1
    _ = submit_chat(writes, "four")
    assert await turns.run_next(AGENT) is not None

    names: list[str] = []
    keys: list[str] = []
    cursor: JsonValue = None
    while True:
        query: dict[str, JsonValue] = {"order": "asc"}
        if cursor is not None:
            query["after"] = cursor
        page = await _page(routes, 1, **query)
        assert _entries(page), "a hidden legacy row must not consume the page"
        names.extend(_names(page))
        keys.extend(_keys(page))
        if (cursor := page["next_cursor"]) is None:
            break
    assert names == ["one", "four"]
    assert keys == ["inbox:1", f"inbox:{hidden_two + 1}"]


async def test_a_byte_cut_resumes_after_the_last_accepted_row_even_if_it_is_a_cli_turn(
    tmp_path: Path,
) -> None:
    writes, turns, routes = await _host(tmp_path)
    _ = submit_chat(writes, "a" * (600 << 10))
    assert await turns.run_next(AGENT) is not None
    publication = _cli_turn(writes, "newer")
    cli_key = TimelineKey.cli_turn(1, publication).wire_key

    first = await _page(routes, 32, order="desc", before_prior_id="latest")
    assert _keys(first) == [cli_key]
    assert first["next_cursor"] == TimelineCursor(TimelineKey.cli_turn(1, publication)).encode()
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
        ({"order": "desc", "before": f"seq1:{MAX_SEQ + 1}:1:1"}, 400, None),
        ({"order": "asc", "after": "seq1:1:2:1"}, 400, None),
        ({"order": "desc", "before": "seq1:1:0:0", "after": "seq1:1:0:0"}, 400, None),
        ({"order": "asc", "before": "seq1:1:0:0"}, 400, None),
        ({"order": "desc", "after": "seq1:1:0:0"}, 400, None),
        (
            {
                "order": "desc",
                "before": AttachedCursor("record-free", "", 0, 0, 1, 1).encode(),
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


async def test_read_cli_turns_page_bounds_by_tuple(tmp_path: Path) -> None:
    writes, _turns, _routes = await _host(tmp_path)
    publication = _cli_turn(writes, "only")
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_cli_turns_page(conn, cursor=None, descending=False, limit=1) == read_cli_turns(
            conn, low=0, high=MAX_SEQ
        )
        assert read_cli_turns_page(conn, cursor=None, descending=True, limit=1) == read_cli_turns(
            conn, low=0, high=MAX_SEQ
        )
        inbox_cursor = TimelineKey.inbox(1)
        cli_cursor = TimelineKey.cli_turn(0, publication)
        assert read_cli_turns_page(conn, cursor=inbox_cursor, descending=False, limit=1) == ()
        assert read_cli_turns_page(conn, cursor=inbox_cursor, descending=True, limit=1) == (
            read_cli_turns(conn, low=0, high=MAX_SEQ)[0],
        )
        assert len(read_cli_turns_page(conn, cursor=cli_cursor, descending=True, limit=1)) == 0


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
    writes, turns, _ = await _host(tmp_path)
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        seen = read_chat_view(conn, born_displayed=True).seen_id
    _cli_turn(writes, "later")

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        view = read_chat_view(conn, born_displayed=True)
    assert view.unread and view.seen_id == seen
    latest = await turns.read_latest_reply(AGENT, authorize=lambda _state: None)
    assert latest == "answer later"


def _call(call_id: str, *, calls: int = 1) -> HostUsageRow:
    return HostUsageRow(
        call_id, 0, fixed_now(), "subscription", "m", calls, 10, 5, 0, None, 0, 0, 0, None, False
    )


def _ledger(writes: HostLocalWrites) -> list[tuple[object, ...]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        return list(conn.execute("SELECT call_id, turn_inbox_id FROM host_llm_usage_ledger"))


async def test_a_cli_turn_and_its_usage_are_one_write(tmp_path: Path) -> None:
    writes, turns, _ = await _host(tmp_path)
    first = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        published = latest_publication_id(conn)
    with (
        pytest.raises(IntegrityError),
        writes.local_turn_transaction(AGENT, write=True) as (conn, _),
    ):
        _ = record_cli_turn(
            conn, "cli:broken", fixed_reply("lost"), now=fixed_now(), usage=(_call("x", calls=0),)
        )
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        assert read_cli_turns(conn, low=0, high=MAX_SEQ) == ()
        assert latest_publication_id(conn) == published, "the failed write published nothing"

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        after = record_cli_turn(
            conn, "cli:kept", fixed_reply("kept"), now=fixed_now(), usage=(_call("y"),)
        )
    assert after == first
    assert _ledger(writes) == [("y", first)]
