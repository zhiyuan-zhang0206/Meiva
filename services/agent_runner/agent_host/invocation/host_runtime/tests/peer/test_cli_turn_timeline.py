"""CLI-origin turns are top-level live timeline rows under one key and one cursor."""

import json
import os
from pathlib import Path
from sqlite3 import IntegrityError
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.live_cursor import AttachedCursor, TimelineCursor
from base.agents.history.live_timeline import LiveCliTurn, LiveTimelineEntry, LiveTimelinePage
from base.agents.history.timeline_item import TimelineItem
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.to_user.delivery.sqlite_store import latest_publication_id
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.tests.ids import AGENT
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_projection import ProjectedTurnQuery
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    CliTurn,
    latest_cli_turn,
    read_cli_turn,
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
PEER = UUID("0190a000-0000-7484-873b-dc20576b7fed")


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


def _attach_home(
    writes: HostLocalWrites,
    *,
    record_path: Path | None = None,
    binding_id: str = "a" * 32,
    record_free: bool = False,
) -> None:
    schema = Path(__file__).resolve().parents[7] / "db" / "schema.sql"
    per_agent = schema.read_text(encoding="utf-8").split("-- Host-level webhook subscriptions")[0]
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for ddl in per_agent.split(";"):
            if ddl.strip():
                _ = conn.execute(ddl)
        if record_free:
            _ = conn.execute("INSERT INTO host_record_free_client VALUES (1)")
        else:
            assert record_path is not None
            _ = conn.execute(
                "INSERT INTO host_client_binding VALUES (1, ?, ?, ?, ?)",
                (binding_id, b"v" * 32, "fixture-cascade", str(record_path)),
            )


def _record_row(kind: str, body: str, offset: int) -> bytes:
    row: dict[str, object] = {
        "type": kind,
        "status": "DONE",
        "step_index": offset,
        "content": body,
        "created_at": f"2026-12-19T00:00:{offset:02d}Z",
        "tool_calls": [],
    }
    return (json.dumps(row) + "\n").encode()


async def _reply(_agent: object, result: HostTurnResult) -> str:
    return f"answer {result.provider_turn_id}"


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
        cli_reply=_reply,
        now=fixed_now,
    )


async def _host(tmp_path: Path) -> tuple[HostLocalWrites, HostTurnExecutor, LocalRoutes]:
    writes = fixture_host(tmp_path)

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        return fixed_reply(turn.inbound.content)

    turns = HostTurnExecutor(writes, execute, fixed_now)
    routes = LocalRoutes(
        writes,
        turns,
        {AGENT: Harness.CLAUDE_CODE},
        OriginPrincipal("o:f"),
        sender_lookup=lambda sender: ("Peer" if sender == PEER else None, None),
        projection=_projection(writes),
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
    descending_names, descending_keys, descending_seqs = await _walk_pages(
        routes, limit, order="desc"
    )
    ascending_names, ascending_keys, ascending_seqs = await _walk_pages(routes, limit, order="asc")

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
    assert ascending_seqs == ["1", "2", "4", "5", "7", "9"]
    assert descending_seqs == ascending_seqs[::-1]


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
    assert _keys(asc)[0] == f"cli:0:{publication}"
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


async def test_hidden_legacy_harness_turns_are_skipped_descending_across_a_page_boundary(
    tmp_path: Path,
) -> None:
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
        query: dict[str, object] = {"order": "desc", "before_prior_id": "latest"}
        if cursor is not None:
            query["before"] = cursor
        page = await _page(routes, 1, **query)
        assert _entries(page), "a hidden legacy row must not consume the page"
        names.extend(_names(page))
        keys.extend(_keys(page))
        if (cursor := page["next_cursor"]) is None:
            break
    assert names == ["four", "one"]
    assert keys == [f"inbox:{hidden_two + 1}", "inbox:1"]


async def test_a_byte_cut_resumes_after_the_last_accepted_row_even_if_it_is_a_cli_turn(
    tmp_path: Path,
) -> None:
    writes, turns, routes = await _host(tmp_path)
    _ = submit_chat(writes, "a" * (600 << 10))
    assert await turns.run_next(AGENT) is not None
    publication = _cli_turn(writes, "newer")
    cli_key = f"cli:1:{publication}"

    first = await _page(routes, 32, order="desc", before_prior_id="latest")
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
    writes, _turns, routes = await _host(tmp_path)
    record = tmp_path / "record.jsonl"
    _attach_home(writes, record_path=record, record_free=record_free)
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
    writes, _turns, routes = await _host(tmp_path)
    record = tmp_path / "record.jsonl"
    _ = record.write_bytes(b"")
    _attach_home(writes, record_path=record)
    status, _page_body = await _response(routes, 2, order="desc", before=before)
    assert status == 400


async def test_attached_route_rejects_replaced_record_and_binding_cursors(
    tmp_path: Path,
) -> None:
    writes, _turns, routes = await _host(tmp_path)
    record = tmp_path / "record.jsonl"
    _ = record.write_bytes(_record_row("USER_INPUT", "Native input", 1))
    _attach_home(writes, record_path=record)
    _ = submit_chat(writes, "first")
    _ = submit_chat(writes, "second")

    first = await _page(routes, 1, order="desc", before_prior_id="latest")
    cursor = first["next_cursor"]
    assert isinstance(cursor, str) and cursor.startswith("attached:")

    replacement = record.with_suffix(".new")
    _ = replacement.write_bytes(record.read_bytes())
    _ = replacement.replace(record)
    status, page = await _response(routes, 1, order="desc", before=cursor, before_prior_id="latest")
    assert (status, page.get("code")) == (409, "attached_cursor_stale")

    fresh = await _page(routes, 1, order="desc", before_prior_id="latest")
    fresh_cursor = fresh["next_cursor"]
    assert isinstance(fresh_cursor, str) and fresh_cursor.startswith("attached:")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("UPDATE host_client_binding SET binding_id=?", ("b" * 32,))
    status, page = await _response(
        routes, 1, order="desc", before=fresh_cursor, before_prior_id="latest"
    )
    assert (status, page.get("code")) == (409, "attached_cursor_stale")


@pytest.mark.parametrize(
    "record_bytes",
    [b"", b'{"type":"USER_INPUT","content":"partial first line"'],
)
async def test_attached_first_page_from_incomplete_record_pages_through_rows(
    tmp_path: Path, record_bytes: bytes
) -> None:
    writes, _turns, routes = await _host(tmp_path)
    record = tmp_path / "record.jsonl"
    _ = record.write_bytes(record_bytes)
    _attach_home(writes, record_path=record)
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
    writes, _turns, _routes = await _host(tmp_path)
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
        turn = read_cli_turn(conn, publication, timeline_seq=seq)
        assert isinstance(turn, CliTurn)
        assert turn.timeline_seq == seq and turn.publication_id == publication
        assert latest_cli_turn(conn) == turn


async def test_a_cli_turn_sorts_by_write_time_after_a_pending_inbox_row(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    _ = submit_chat(writes, "done")
    assert await turns.run_next(AGENT) is not None
    _ = submit_chat(writes, "pending")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        after = record_cli_turn(
            conn, "cli:after-pending", fixed_reply("answer after pending"), now=fixed_now()
        )
    assert after == 1, "after_inbox_id still names the inbox row the turn follows"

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
    writes, turns, _ = await _host(tmp_path)
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        seen = read_chat_view(conn, born_displayed=True).seen_seq
    _cli_turn(writes, "later")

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
        assert latest_cli_turn(conn) is None
        assert conn.execute(
            "SELECT count(*) FROM agent_timeline_row WHERE kind = 'cli_turn'"
        ).fetchone() == (0,)
        assert latest_publication_id(conn) == published, "the failed write published nothing"

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        after = record_cli_turn(
            conn, "cli:kept", fixed_reply("kept"), now=fixed_now(), usage=(_call("y"),)
        )
    assert after == first
    assert _ledger(writes) == [("y", first)]
