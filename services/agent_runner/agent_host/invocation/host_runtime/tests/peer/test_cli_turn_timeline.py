"""A turn an external CLI ran by itself is on the live timeline after the row it follows."""

import json
from pathlib import Path
from sqlite3 import IntegrityError

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.inbox.host_write import OriginPrincipal
from base.agents.to_user.delivery.sqlite_store import latest_publication_id
from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.tests.signing import AGENT
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn import HostTurnExecutor
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnInput,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.provider.usage_record import HostUsageRow
from services.agent_runner.agent_host.invocation.settlement.cli_turns import (
    read_cli_turns,
    record_cli_turn,
)

from ...peer.chat_view import read_chat_view
from ...routes import LocalRoutes
from ..host_fixture import fixed_now, fixed_reply, fixture_host, submit_chat

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])


def _cli_turn(writes: HostLocalWrites, name: str) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        assert record_cli_turn(conn, f"cli:{name}", fixed_reply(name), now=fixed_now()) is not None


async def _host(tmp_path: Path) -> tuple[HostLocalWrites, HostTurnExecutor, LocalRoutes]:
    writes = fixture_host(tmp_path)

    async def execute(turn: HostTurnInput) -> HostTurnResult:
        return fixed_reply(turn.inbound.content)

    async def reply(_agent: object, result: HostTurnResult) -> str:
        return f"answer {result.provider_turn_id}"

    turns = HostTurnExecutor(writes, execute, fixed_now, resolve_reply=reply)
    routes = LocalRoutes(
        writes, turns, {AGENT: Harness.CLAUDE_CODE}, OriginPrincipal("o:f"), {}, 0, {}, {}
    )
    return writes, turns, routes


async def _page(routes: LocalRoutes, **query: JsonValue) -> dict[str, JsonValue]:
    body = json.dumps({"agent": str(AGENT), "scope_generation": 0, "limit": 2, **query})
    status, raw, _ = await routes.apply_operator(
        "timeline", AGENT, 0, body.encode(), lambda _trust, _state: None
    )
    assert status == 200
    return _OBJECT.validate_json(raw)


def _names(page: dict[str, JsonValue]) -> list[str]:
    return [
        str(entry["reply"]) if entry.get("entry_kind") == "cli_turn" else str(entry["input"])
        for entry in _ROWS.validate_python(page["entries"])
    ]


async def test_each_cli_turn_is_on_one_page_right_after_the_row_it_follows(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    _cli_turn(writes, "before any input")
    for name in ("one", "two", "three"):
        _ = submit_chat(writes, name)
        assert await turns.run_next(AGENT) is not None
        if name != "two":
            _cli_turn(writes, f"after {name}")

    newest: list[str] = []
    cursor: JsonValue = None
    while True:
        page = await _page(routes, order="desc", **({"before_id": cursor} if cursor else {}))
        newest.extend(_names(page))
        if (cursor := page["next_before_id"]) is None:
            break
    oldest: list[str] = []
    cursor = 0
    while cursor is not None:
        page = await _page(routes, order="asc", after_id=cursor)
        oldest.extend(_names(page))
        cursor = page["next_after_id"]

    expected = [
        "answer before any input",
        "one",
        "answer after one",
        "two",
        "three",
        "answer after three",
    ]
    assert oldest == expected
    assert newest == expected[::-1]


async def test_a_cli_turn_is_unread_and_the_last_message(tmp_path: Path) -> None:
    writes, turns, _ = await _host(tmp_path)
    _ = submit_chat(writes, "one")
    assert await turns.run_next(AGENT) is not None
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        seen = read_chat_view(conn).seen_id
    _cli_turn(writes, "later")

    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        view = read_chat_view(conn)
    assert view.unread and view.seen_id == seen
    latest = await turns.read_latest_reply(AGENT, authorize=lambda _trust, _state: None)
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
