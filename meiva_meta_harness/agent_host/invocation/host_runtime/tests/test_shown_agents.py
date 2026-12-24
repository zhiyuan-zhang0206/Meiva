"""An Agent the user shows is listed, on every surface, whatever it was born with."""

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest
from pydantic import JsonValue, TypeAdapter

from base.api_contracts.agent_contract import Harness
from base.api_contracts.conversation.live_chat import (
    LiveOperations,
    LiveUserAgent,
    SetChatVisibility,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests.service_fixture import (
    background,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.domain.peer_contract.tests.ids import CLUSTER
from meiva_meta_harness.domain.peer_contract.trust import canonical_json
from meiva_meta_harness.domain.to_user.delivery.sqlite_store import append_inline_publication

from ..host_local_api import HostLocalAPI, LocalRosterSnapshot, roster_rows
from ..user_views.chat_view import write_chat_view
from ..user_views.user_activity import UserActivity, WorkerIdentity

_PARENT = UUID("0190a000-0000-7000-8000-000000000001")
_CHILD = UUID("0190a000-0000-7000-8000-000000000002")
_REPLY = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])


class _NoWake:
    def wake(self, agent: UUID) -> None:
        pytest.fail(f"a roster read must not wake {agent}")


async def _unused(*_args: object) -> tuple[int, bytes, str]:
    raise AssertionError("a roster read performs no user action")


class _Host:
    """One host that runs a working child, and its parent too unless the parent is remote."""

    def __init__(self, root: Path, *, born_displayed: bool, local_parent: bool = True) -> None:
        self.born_displayed = born_displayed
        node = HostLocalNode(
            root, root / "host.db", CLUSTER, frozenset({"mini", "air"}), "mini", False, 2, Lock()
        )
        self.writes = HostLocalWrites(node, lambda _principal, _agent: False, _NoWake())
        agents = (_PARENT, _CHILD) if local_parent else (_CHILD,)
        for agent in agents:
            (root / str(agent)).mkdir()
            self.writes.activate(agent)
            record_hosted(node.host_db, agent)
        activity = UserActivity(
            self.writes,
            dict.fromkeys(agents, Harness.MEIVA),
            lambda _agent: None,
            background(),
            {},
            {_CHILD: WorkerIdentity(_PARENT, None, born_displayed, None)},
            birth_displays=lambda agent: agent != _CHILD or born_displayed,
            running_turn_id=lambda agent: "turn" if agent == _CHILD else None,
        )
        self.api = HostLocalAPI(
            writes=self.writes,
            apply=_unused,
            local_agents=lambda: agents,
            activity=activity.read,
            activities=activity.read_many,
            records=activity.records_of,
            local_children=activity.children,
            workers=activity.workers,
        )

    def choose(self, *, hidden: bool) -> None:
        with self.writes.local_turn_transaction(_CHILD, write=True) as (conn, _):
            _ = write_chat_view(
                conn,
                SetChatVisibility(action="set_chat_visibility", hidden=hidden),
                born_displayed=self.born_displayed,
            )

    async def roster(self, *peers: LocalRosterSnapshot) -> dict[UUID, Mapping[str, JsonValue]]:
        snapshot = (await self.api.read_roster())[0]
        body = canonical_json({"agents": roster_rows(None, (snapshot, *peers))})
        rows = _ROWS.validate_python(_REPLY.validate_json(body)["agents"])
        return {UUID(str(row["agent"])): row for row in rows}


def _hidden_workers(row: Mapping[str, JsonValue]) -> tuple[object, list[str]]:
    workers = _ROWS.validate_python(row.get("descendants", []))
    return row["active_hidden_descendants_count"], [str(worker["agent"]) for worker in workers]


def _hidden_flag(row: Mapping[str, JsonValue]) -> object:
    return _REPLY.validate_python(row["chat_view"])["hidden"]


async def test_a_born_hidden_agent_the_user_shows_gets_its_own_row(tmp_path: Path) -> None:
    host = _Host(tmp_path, born_displayed=False)
    counted = (1, [str(_CHILD)])
    before = await host.roster()
    assert set(before) == {_PARENT}
    assert _hidden_workers(before[_PARENT]) == counted

    host.choose(hidden=False)
    shown = await host.roster()
    assert set(shown) == {_PARENT, _CHILD}
    assert _hidden_flag(shown[_CHILD]) is False
    assert json.dumps(shown[_CHILD]["parent"]).count(str(_PARENT)) == 1
    # It is its own row now, not one of its parent's hidden workers.
    assert _hidden_workers(shown[_PARENT]) == (0, [])

    host.choose(hidden=True)
    hidden_again = await host.roster()
    assert set(hidden_again) == {_PARENT}
    assert _hidden_workers(hidden_again[_PARENT]) == counted


async def test_a_born_hidden_agent_with_a_new_message_gets_its_own_row(tmp_path: Path) -> None:
    host = _Host(tmp_path, born_displayed=False)
    assert set(await host.roster()) == {_PARENT}

    with host.writes.local_turn_transaction(_CHILD, write=True) as (conn, _):
        _ = append_inline_publication(conn, "news", "Finished", created_at=datetime.now(UTC))

    rows = await host.roster()
    assert _hidden_flag(rows[_CHILD]) is False
    assert json.dumps(rows[_CHILD]["parent"]).count(str(_PARENT)) == 1


async def test_an_agent_born_shown_keeps_its_row_when_the_user_hides_it(tmp_path: Path) -> None:
    host = _Host(tmp_path, born_displayed=True)
    host.choose(hidden=True)
    rows = await host.roster()
    assert _hidden_flag(rows[_CHILD]) is True
    assert _hidden_workers(rows[_PARENT]) == (0, [])


async def test_an_agent_whose_parent_is_on_another_host_follows_the_same_rule(
    tmp_path: Path,
) -> None:
    host = _Host(tmp_path, born_displayed=False, local_parent=False)
    parent = LocalRosterSnapshot(
        node="air",
        agents=(
            LiveUserAgent(
                agent=_PARENT,
                harness=Harness.MEIVA,
                node="air",
                capabilities=LiveOperations(stop=False),
            ),
        ),
        parents={},
        workers=(),
    )
    assert set(await host.roster(parent)) == {_PARENT}
    host.choose(hidden=False)
    rows = await host.roster(parent)
    assert set(rows) == {_PARENT, _CHILD}
    assert _hidden_workers(rows[_PARENT]) == (0, [])
