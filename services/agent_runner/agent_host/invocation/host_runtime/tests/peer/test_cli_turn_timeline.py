"""A turn an external CLI ran by itself is on the live timeline after the row it follows."""

import json
import os
from pathlib import Path
from sqlite3 import IntegrityError
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.agents.history.live_timeline import LiveTimelinePage
from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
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


async def _page(routes: LocalRoutes, limit: int = 2, **query: JsonValue) -> dict[str, JsonValue]:
    body = json.dumps({"agent": str(AGENT), "limit": limit, **query})
    status, raw, _ = await routes.apply_operator(
        "timeline", AGENT, body.encode(), lambda _trust, _state: None
    )
    assert status == 200
    return _OBJECT.validate_json(raw)


def _replies(turns: JsonValue) -> list[str]:
    return [str(turn["reply"]) for turn in _ROWS.validate_python(turns)]


def _names(page: dict[str, JsonValue], *, descending: bool) -> list[str]:
    """The page's rows in page order, each inbox row with the CLI turns that follow it."""
    names: list[str] = []
    for entry in _ROWS.validate_python(page["entries"]):
        assert "entry_kind" not in entry, "a CLI turn is never a top-level timeline entry"
        group = [str(entry["input"]), *_replies(entry.get("cli_turns", []))]
        names.extend(group[::-1] if descending else group)
    leading = _replies(page.get("leading_cli_turns", []))
    return [*names, *leading[::-1]] if descending else [*leading, *names]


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
async def test_each_cli_turn_is_on_one_page_after_the_row_it_follows(
    tmp_path: Path, limit: int
) -> None:
    routes = await _timeline(tmp_path)
    newest: list[str] = []
    keys: list[int] = []
    cursor: JsonValue = None
    while True:
        query = {"before_id": cursor} if cursor else {}
        page = await _page(routes, limit, order="desc", **query)
        newest.extend(_names(page, descending=True))
        keys.extend(int(str(entry["inbox_id"])) for entry in _ROWS.validate_python(page["entries"]))
        if (cursor := page["next_before_id"]) is None:
            break
        assert cursor == keys[-1], "the cursor is the inbox id of the page's last row"
    oldest: list[str] = []
    cursor = 0
    while cursor is not None:
        page = await _page(routes, limit, order="asc", after_id=cursor)
        oldest.extend(_names(page, descending=False))
        cursor = page["next_after_id"]

    assert oldest == _EXPECTED
    assert newest == _EXPECTED[::-1]
    assert keys == sorted(set(keys), reverse=True), "each row has one strictly ordered key"


async def test_a_byte_cut_resumes_after_the_last_whole_inbox_group(tmp_path: Path) -> None:
    writes, turns, routes = await _host(tmp_path)
    older = submit_chat(writes, "a" * (260 << 10))
    assert await turns.run_next(AGENT) is not None
    _cli_turn(writes, "older")
    newer = submit_chat(writes, "b" * (260 << 10))
    assert await turns.run_next(AGENT) is not None
    _cli_turn(writes, "newer")
    first = await _page(routes, order="desc", before_prior_id="latest")
    assert first["next_before_id"] == newer
    (row,) = _ROWS.validate_python(first["entries"])
    assert row["inbox_id"] == newer and _replies(row["cli_turns"]) == ["answer newer"]
    second = await _page(routes, order="desc", before_id=newer, before_prior_id="latest")
    assert second["next_before_id"] is None
    (row,) = _ROWS.validate_python(second["entries"])
    assert row["inbox_id"] == older and _replies(row["cli_turns"]) == ["answer older"]


def _without_wall_clock(page: dict[str, JsonValue]) -> dict[str, JsonValue]:
    """The page with the accept time of its inputs, the one wall-clock field, pinned."""
    entries = [
        {**entry, "input_created_at": fixed_now().isoformat()}
        for entry in _ROWS.validate_python(page["entries"])
    ]
    return {**page, "entries": list[JsonValue](entries)}


async def test_the_web_fixture_is_the_real_producer_output_and_keeps_its_contract(
    tmp_path: Path,
) -> None:
    routes = await _timeline(tmp_path)
    first = await _page(routes, order="desc")
    second = await _page(routes, order="desc", before_id=first["next_before_id"])
    for page in (first, second):
        _ = LiveTimelinePage.model_validate_json(json.dumps(page))
    pages = [_without_wall_clock(first), _without_wall_clock(second)]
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
