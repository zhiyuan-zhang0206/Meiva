"""A real Host runs the scripts an Agent schedules: only a script that sends a message wakes one."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from contextlib import closing
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from uuid import UUID

import httpx
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
    read_schedules,
)
from meiva_meta_harness.browser_http.contracts.schedules import (
    HostScheduleEntry,
    ScheduleRunView,
    schedule_key,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    configure_node,
    get_when,
    serve_fixture,
    start_host,
    user_cli,
    write_user_cli_home,
)

_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])
_RUNS = TypeAdapter(list[ScheduleRunView])

# Written the way scripts were before 2026-12-18: aliases as numbers, no operation key, two
# receivers in one round, and a message of its own before it raises.
_POLL = """
import json
from pathlib import Path

import meiva

state = Path("state.json")
seen = json.loads(state.read_text())["seen"] if state.exists() else ""
feed = Path("../../feed.txt")
item = feed.read_text() if feed.exists() else ""
if item == "broken":
    meiva.agents.send_message(43, "the poll saw a broken feed")
    raise RuntimeError("the feed is broken")
if item != seen:
    meiva.agents.send_message(42, f"new item: {item}")
    meiva.agents.send_message(43, f"copy of: {item}")
    state.write_text(json.dumps({"seen": item}))
print("checked", item or "nothing")
"""
_SETUP = f"""
import os

import meiva

made = meiva.schedules.every(300, name="poll-feed", script={_POLL!r}, timeout_seconds=60)
assert made.script and made.message is None
assert str(meiva.self.AGENT_ID) == os.environ["MEIVA_AGENT_ID"]
meiva.schedules.cancel(int(os.environ["MEIVA_SCHEDULE_ID"]))
"""


def _agent_db(home: Path) -> Path:
    return home / "state" / "agents" / str(AGENT) / "agent.db"


def _seed_setup(home: Path) -> None:
    now = datetime.now(UTC)
    with AGENT_DB.write(_agent_db(home), darwin=False, timeout_s=5) as conn:
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="setup",
                description=None,
                trigger=ScheduleTrigger(kind="at", timezone="UTC", run_at=now),
                action="script",
                timeout_seconds=60,
                next_fire_at=now,
                created_by=f"agent:{AGENT}",
                script_text=_SETUP,
            ),
            now=now,
        )


class _Page:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.target: dict[str, str | int] = {}

    async def find_poll(self) -> HostScheduleEntry:
        def named(reply: httpx.Response) -> list[HostScheduleEntry]:
            if reply.status_code != 200:
                return []
            rows = _ROWS.validate_python(_OBJECT.validate_json(reply.content)["schedules"])
            entries = [
                HostScheduleEntry.model_validate_json(httpx.Response(200, json=r).content)
                for r in rows
            ]
            return [entry for entry in entries if entry.name == "poll-feed"]

        [entry] = named(await get_when(self.client, "/api/schedules", lambda r: bool(named(r))))
        self.target = {
            "host": "mini",
            "scope": "local_agent",
            "scope_agent": str(AGENT),
            "id": entry.id,
        }
        return entry

    async def runs(self, count: int) -> list[ScheduleRunView]:
        """The run history, the latest first, once `count` runs ended."""

        def ended(reply: httpx.Response) -> bool:
            if reply.status_code != 200:
                return False
            runs = _RUNS.validate_json(reply.content)
            return len(runs) >= count and all(run.ok is not None for run in runs)

        query = "&".join(f"{name}={value}" for name, value in self.target.items())
        reply = await get_when(self.client, f"/api/schedules/runs?{query}", ended)
        runs = _RUNS.validate_json(reply.content)
        assert len(runs) == count
        return runs

    async def run_now(self, count: int) -> ScheduleRunView:
        started = await self.client.post("/api/schedules/run-now", json=self.target)
        assert started.status_code == 200, started.text
        return (await self.runs(count))[0]

    async def wakes(self, agent: UUID, count: int) -> list[dict[str, JsonValue]]:
        """The schedule messages in the Agent's timeline, once each of `count` was answered."""

        def rows(reply: httpx.Response) -> list[dict[str, JsonValue]]:
            return _ROWS.validate_python(_OBJECT.validate_json(reply.content)["items"])

        def answered(reply: httpx.Response) -> bool:
            if reply.status_code != 200:
                return False
            replies = [row for row in rows(reply) if row["kind"] == "assistant_message"]
            return len(replies) >= count

        reply = await get_when(self.client, f"/api/agents/{agent}/timeline?limit=256", answered)
        found = rows(reply)
        assert not [row for row in found if row["kind"] == "user_message"]
        woken = [row for row in found if row.get("note_type") == "scheduled_wake"]
        assert len(woken) == count, [(row["kind"], row["source"], row["payload"]) for row in found]
        return woken


def _fire_an_hour_ago(home: Path, schedule_id: int) -> None:
    due = (datetime.now(UTC) - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    with closing(sqlite3.connect(_agent_db(home))) as conn, conn:
        _ = conn.execute("UPDATE schedules SET next_fire_at = ? WHERE id = ?", (due, schedule_id))


async def _assert_only_the_sdk_creates(client: httpx.AsyncClient) -> None:
    script = {"name": "x", "trigger_kind": "every", "interval_seconds": 60, "script": "print(1)"}
    for path in ("/api/schedules", "/api/schedules/create", "/schedules", "/host-schedules"):
        refused = await client.post(path, json=script)
        assert refused.status_code in {404, 405}, (path, refused.text)


async def _assert_new_content_wakes_once(page: _Page, feed: Path) -> None:
    for count in (1, 2):
        assert (await page.run_now(count)).ok is True
    _ = await page.wakes(AGENT, 0)
    _ = await page.wakes(OTHER_AGENT, 0)

    _ = feed.write_text("first")
    for count in (3, 4):
        assert (await page.run_now(count)).ok is True
    [wake] = await page.wakes(AGENT, 1)
    assert (wake["source"], wake["payload"]) == (f"agent:{AGENT}", "new item: first")
    [copy] = await page.wakes(OTHER_AGENT, 1)
    assert (copy["source"], copy["payload"]) == (f"agent:{AGENT}", "copy of: first")


async def _assert_failures_wake_the_owner_once(page: _Page, feed: Path) -> None:
    _ = feed.write_text("broken")
    for count in (5, 6):
        failed = await page.run_now(count)
        assert failed.ok is False and "the feed is broken" in (failed.note or "")
    [_, notice] = await page.wakes(AGENT, 2)
    assert "poll-feed" in str(notice["payload"])
    assert "the feed is broken" in str(notice["payload"])


async def _assert_the_cli_shows_the_log(home: Path, schedule_id: int) -> None:
    key = schedule_key("mini", "local_agent", schedule_id, str(AGENT))
    code, out, error = await user_cli(home, "schedules", "logs", key)
    assert (code, error) == (0, "") and "RuntimeError: the feed is broken" in out


async def _assert_it_ran_once_for_the_missed_hour(page: _Page) -> None:
    """Twelve slots went by while the Host was down."""
    assert (await page.runs(7))[0].ok is True
    again = await page.find_poll()
    assert again.next_launch_at is not None
    assert again.next_launch_at > datetime.now(UTC)
    assert again.last_error is None
    _ = await page.wakes(AGENT, 2)
    assert len(await page.runs(7)) == 7


async def test_only_new_content_or_a_first_failure_wakes_an_agent(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    home = tmp_path.resolve()
    port, peer_port, browser_port = (unused_tcp_port_factory() for _ in range(3))
    config = configure_node(home, port, sdk_peer_port=peer_port, numbered=True)
    write_user_cli_home(home, browser_port)
    feed = home / "workspace" / "feed.txt"
    start = partial(start_host, home, config, browser_port=browser_port)
    async with httpx.AsyncClient(
        base_url=f"http://127.0.0.1:{browser_port}",
        headers={"Authorization": f"Bearer {HOST_TOKEN}"},
        trust_env=False,
    ) as client:
        page = _Page(client)
        async with serve_fixture(home, "first.log", start):
            _ = await get_when(client, "/api/schedules", lambda reply: reply.status_code == 200)
        _seed_setup(home)
        async with serve_fixture(home, "second.log", start):
            poll = await page.find_poll()
            assert (poll.action, poll.interval_seconds) == ("script", 300)
            await _assert_only_the_sdk_creates(client)
            await _assert_new_content_wakes_once(page, feed)
            await _assert_failures_wake_the_owner_once(page, feed)
            await _assert_the_cli_shows_the_log(home, poll.id)

        _ = feed.write_text("first")
        _fire_an_hour_ago(home, poll.id)
        async with serve_fixture(home, "third.log", start):
            await _assert_it_ran_once_for_the_missed_hour(page)
    with AGENT_DB.read(_agent_db(home), timeout_s=5) as conn:
        assert [row.name for row in read_schedules(conn)] == ["poll-feed"]
