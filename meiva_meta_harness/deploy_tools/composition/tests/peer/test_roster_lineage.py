"""A listed Agent nests under its nearest listed ancestor across Agents missing from the roster."""

from collections.abc import Mapping
from typing import NotRequired, TypedDict
from uuid import UUID

from pydantic import TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveAgentParent,
    LiveOperations,
    LiveUserAgent,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.host_local_api import (
    LocalRosterSnapshot,
    roster_answer,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_roster import (
    roster_parent_links,
    visible_roster,
)


class _Parent(TypedDict):
    agent: str


class _Row(TypedDict):
    agent: str
    parent: NotRequired[_Parent]
    active: NotRequired[bool]
    active_descendants_count: NotRequired[int]


class _Roster(TypedDict):
    agents: list[_Row]


_ROSTER = TypeAdapter(_Roster)
_ROWS = TypeAdapter(list[_Row])
_CEO = UUID("0190a000-0000-7000-8000-000000000101")
_LEAD = UUID("0190a000-0000-7000-8000-000000000102")
_WORKER = UUID("0190a000-0000-7000-8000-000000000103")
_NUMBERS = {_CEO: 101, _LEAD: 102, _WORKER: 103}


def _row(agent: UUID, parent: UUID | None = None, *, working: bool = False) -> LiveUserAgent:
    return LiveUserAgent(
        agent=agent,
        harness=Harness.CLAUDE_CODE,
        node="mini",
        capabilities=LiveOperations(stop=True),
        alias=None if agent not in _NUMBERS else str(_NUMBERS[agent]),
        status="running" if working else "idling",
        working=working,
        parent=None if parent is None else LiveAgentParent(agent=parent),
    )


def _parents(rows: list[_Row]) -> dict[str, str | None]:
    return {row["agent"]: row["parent"]["agent"] if "parent" in row else None for row in rows}


# meiva:note
# An agent whose runtime resume is refused at startup leaves the live roster while its registry
# entry still names its parent. Its child must nest under that parent, not surface beside it.
def test_a_child_of_an_agent_absent_from_the_roster_nests_under_its_nearest_listed_ancestor() -> (
    None
):
    agents = (_row(_CEO), _row(_WORKER, _LEAD, working=True))
    registry = {_LEAD: _CEO, _WORKER: _LEAD}
    snapshot = LocalRosterSnapshot(
        node="mini",
        agents=agents,
        workers=(),
        parents=registry | roster_parent_links({row.agent: row for row in agents}, ()),
    )
    status, body, _ = roster_answer(None, (snapshot,), ())
    assert status == 200
    rows = _ROSTER.validate_json(body)["agents"]
    assert _parents(rows) == {str(_CEO): None, str(_WORKER): str(_CEO)}
    ceo = next(row for row in rows if row["agent"] == str(_CEO))
    assert ceo.get("active") is True and ceo.get("active_descendants_count") == 1


def _visible_parents(
    entries: Mapping[UUID, LiveUserAgent], links: Mapping[UUID, UUID]
) -> dict[str, str | None]:
    rows = visible_roster(dict(entries), (), parent_links=links)
    return _parents(_ROWS.validate_json(TypeAdapter(list[dict[str, object]]).dump_json(rows)))


def test_a_multi_hop_chain_of_absent_agents_bridges_to_the_nearest_listed_ancestor() -> None:
    first = UUID("0190a000-0000-7000-8000-00000000a001")
    second = UUID("0190a000-0000-7000-8000-00000000a002")
    leaf = UUID("0190a000-0000-7000-8000-00000000a003")
    entries = {_CEO: _row(_CEO), leaf: _row(leaf, second)}
    links = {first: _CEO, second: first, leaf: second}
    assert _visible_parents(entries, links) == {str(_CEO): None, str(leaf): str(_CEO)}


def test_a_cycle_among_absent_agents_leaves_the_listed_child_at_the_top_level() -> None:
    first = UUID("0190a000-0000-7000-8000-00000000b001")
    second = UUID("0190a000-0000-7000-8000-00000000b002")
    leaf = UUID("0190a000-0000-7000-8000-00000000b003")
    entries = {_CEO: _row(_CEO), leaf: _row(leaf, first)}
    links = {first: second, second: first, leaf: first}
    assert _visible_parents(entries, links) == {str(_CEO): None, str(leaf): None}
