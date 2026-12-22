"""`list_agents` orders and pages by last activity, and reads it with the rest of the row."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import ValidationError

from base.api_contracts.conversation.live_chat import SetChatVisibility
from base.api_contracts.host.agent_roster import AgentDirectoryQuery, RosterAgent
from base.api_contracts.identity import birth_time, build_agent_uuid
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    result_turn_key,
)
from meiva_meta_harness.agent_host.invocation.settlement.open_turn import (
    OpenTurn,
    record_open_turn,
)
from meiva_meta_harness.agent_host.invocation.settlement.projection_store import (
    write_projected_turn,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER

from ..capabilities.directory import collect_agents_page
from ..user_views.agent_label import RosterFacts, ShownLabels
from ..user_views.chat_view import write_chat_view

_BORN = datetime(2026, 12, 1, tzinfo=UTC)


def _agent(minute: int, tail: int = 0) -> UUID:
    moment = _BORN + timedelta(minutes=minute)
    return build_agent_uuid(
        timestamp_ms=int(moment.timestamp() * 1000), random_bytes=tail.to_bytes(10, "big")
    )


def _at(minute: int) -> datetime:
    return _BORN + timedelta(minutes=minute)


# Numbers run against age and activity, so an order by number would show.
_QUIET = _agent(20)  # never active: it counts from its birth
_EARLY = _agent(1)
_TIE_LOW = _agent(2, 1)
_TIE_HIGH = _agent(2, 2)
_REMOTE = _agent(0)
_NUMBERS = {_QUIET: 1, _EARLY: 2, _TIE_LOW: 9, _TIE_HIGH: 8}
_ACTIVE = {_EARLY: _at(40), _TIE_LOW: _at(30), _TIE_HIGH: _at(30), _QUIET: None}
_ORDER = [_EARLY, _TIE_HIGH, _TIE_LOW, _REMOTE, _QUIET]


def _facts(agents: Sequence[UUID]) -> dict[UUID, RosterFacts]:
    return {agent: RosterFacts(None, True, _ACTIVE[agent]) for agent in agents}


def _page(query: AgentDirectoryQuery) -> tuple[list[UUID], str | None, int | None]:
    peer = RosterAgent(
        agent=_REMOTE,
        harness="meiva",
        node="air",
        display_to_user=True,
        alias=None,
        label=None,
        last_active_at=_at(25),
    )
    page = collect_agents_page(
        peers=(peer,),
        unavailable_hosts=(),
        provider_roster=tuple(_ACTIVE),
        cluster_alias_for=_NUMBERS.get,
        facts=_facts,
        query=query,
    )
    return [UUID(row.uuid) for row in page.agents], page.next_cursor, page.total


def test_birth_time_is_the_timestamp_of_the_uuid() -> None:
    assert birth_time(_QUIET) == _at(20)


@pytest.mark.parametrize("limit", [1, 2, 3, 5])
def test_pages_follow_last_activity_then_uuid(limit: int) -> None:
    seen: list[UUID] = []
    cursor: str | None = None
    while True:
        rows, cursor, total = _page(AgentDirectoryQuery(limit=limit, cursor=cursor))
        assert total == len(_ORDER) - len(seen)
        seen += rows
        if cursor is None:
            break
    assert seen == _ORDER


@pytest.mark.parametrize(
    "cursor", ["", "500", "not a cursor", "MTIz", "MTpub3QtYS11dWlk", "MDAx" * 80]
)
def test_a_cursor_list_agents_did_not_return_is_refused(cursor: str) -> None:
    with pytest.raises(ValidationError, match="cursor"):
        _ = AgentDirectoryQuery(cursor=cursor)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"a directory read must not wake {agent}")


def _writes(root: Path, agent: UUID) -> HostLocalWrites:
    node = HostLocalNode(
        root, root / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    writes = HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())
    (root / str(agent)).mkdir()
    writes.activate(agent)
    record_local(node.host_db, node.local_node, agent)
    return writes


def test_activity_comes_from_closed_and_open_turns(tmp_path: Path) -> None:
    writes = _writes(tmp_path, _EARLY)
    shown = ShownLabels(writes, lambda _agent: "Born", lambda _agent: False)

    def facts() -> RosterFacts:
        return shown.facts((_EARLY,))[_EARLY]

    assert facts() == RosterFacts("Born", False, None)
    with writes.local_turn_transaction(_EARLY, write=True) as (conn, _):
        result = ProjectedTurnResult(harness="codex", session_id="s", provider_turn_id="t1")
        _ = write_projected_turn(
            conn,
            ProjectedTurn(
                turn_key=result_turn_key(result),
                status=ProjectedTurnStatus.COMPLETED,
                result=result,
                ended_at="2026-12-02T00:00:00+00:00",
                origin="harness",
            ),
        )
        _ = write_chat_view(
            conn,
            SetChatVisibility(action="set_chat_visibility", hidden=False),
            born_displayed=False,
        )
    assert facts() == RosterFacts("Born", True, datetime(2026, 12, 2, tzinfo=UTC))
    with writes.local_turn_transaction(_EARLY, write=True) as (conn, _):
        at = "2026-12-04T00:00:00+00:00"
        record_open_turn(conn, OpenTurn("codex", "s", "t2", at, at))
    assert facts().last_active_at == datetime(2026, 12, 4, tzinfo=UTC)


@pytest.mark.parametrize(
    "damage",
    [
        "DROP TABLE host_projected_turns",
        "INSERT INTO host_open_turn (singleton, harness, provider_turn_id, active_at) "
        "VALUES (1, 'codex', 't', 'not-a-date')",
    ],
)
def test_an_unreadable_activity_record_keeps_the_agent_listed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, damage: str
) -> None:
    writes = _writes(tmp_path, _EARLY)
    with writes.local_turn_transaction(_EARLY, write=True) as (conn, _):
        _ = conn.execute(damage)
    shown = ShownLabels(writes, lambda _agent: "Born", lambda _agent: True)

    assert shown.facts((_EARLY,))[_EARLY] == RosterFacts("Born", True, None)
    assert f"Last activity unavailable for agent {_EARLY}" in caplog.text
