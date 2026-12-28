"""Moves between two real Host processes that are killed with SIGKILL partway; only the CLI is fake."""

import asyncio
import os
import sys
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path

import httpx
import psutil
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import (
    NewSchedule,
    insert_schedule,
)
from meiva_meta_harness.deploy_tools.composition.tests.watched_host import (
    HELD_PLACE,
    HOLD_PLACE,
    assert_opened_off_the_loop,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT
from meiva_meta_harness.storage.schemas.agent import AGENT_DB
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    agent_list_when,
    get_when,
    read_node_document,
    save_node_config,
    start_host,
    user_key,
)
from tests.integration.browser_http.node_user_fixture import configure_user_relay

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_AGENT = f"/api/agents/{AGENT}"
_TIMELINE = f"{_AGENT}/timeline?limit=256"
_DUE = datetime(2099, 12, 13, 17, 0, tzinfo=UTC)
_BYTES = bytes(range(256)) * 4096
# The names `configure_user_relay` gives: the Agent starts on `mini` and moves to `air`.
_FROM, _TO = "mini", "air"


class _Host:
    """One Host process over a home that outlives it."""

    def __init__(self, home: Path, config: Path, browser_port: int) -> None:
        self.home, self.config, self.browser_port = home, config, browser_port
        self.process: asyncio.subprocess.Process | None = None
        self.orphans: list[psutil.Process] = []
        self.client = httpx.AsyncClient(
            base_url=f"http://127.0.0.1:{browser_port}",
            headers={"Authorization": f"Bearer {HOST_TOKEN}"},
            trust_env=False,
            timeout=30,
        )

    def env(self) -> dict[str, str]:
        return {
            "HOME": str(self.home),
            "PATH": os.defpath,
            "MEIVA_HOME": str(self.home),
            "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
        }

    async def start(self) -> None:
        with (self.home / "host.log").open("ab") as log:
            self.process = await start_host(
                self.home, self.config, self.env(), log, browser_port=self.browser_port
            )
        _ = await agent_list_when(self.client, lambda reply: reply.status_code == 200)

    def _children(self) -> list[psutil.Process]:
        assert self.process is not None
        with suppress(psutil.NoSuchProcess):
            return psutil.Process(self.process.pid).children(recursive=True)
        return []

    async def kill(self) -> None:
        """SIGKILL, as a power cut would: nothing is flushed or closed."""
        assert self.process is not None
        self.orphans += self._children()
        self.process.kill()
        _ = await self.process.wait()

    async def close(self) -> None:
        if self.process is not None and self.process.returncode is None:
            self.orphans += self._children()
            self.process.terminate()
            try:
                _ = await asyncio.wait_for(self.process.wait(), 10)
            except TimeoutError:
                await self.kill()
        for orphan in self.orphans:
            with suppress(psutil.NoSuchProcess):
                orphan.kill()
        await self.client.aclose()


@asynccontextmanager
async def _cluster(
    tmp_path: Path, port: Callable[[], int]
) -> AsyncGenerator[tuple[_Host, _Host, Path]]:
    """The Host the Agent is on, the empty one, and the Agent's workspace; both running."""
    source, target = tmp_path.resolve() / "source", tmp_path.resolve() / "target"
    source.mkdir()
    target.mkdir()
    ports = [port() for _ in range(6)]
    empty, holding = configure_user_relay(
        target, source, ports[0], ports[1], ports[2], ports[3], ports[3]
    )
    # The target's own `workspace` directory exists, so the Agent needs a path of its own.
    workspace = source / "workspaces" / "research"
    workspace.mkdir(parents=True)
    document = read_node_document(source, holding)
    (agent,) = _ROWS.validate_python(document["agents"])
    agent["workspace"] = str(workspace)
    document["agents"] = [agent]
    save_node_config(source, holding, document)
    here, there = _Host(source, holding, ports[4]), _Host(target, empty, ports[5])
    try:
        await here.start()
        await there.start()
        yield here, there, workspace
    except BaseException as exc:
        for host in (here, there):
            log = host.home / "host.log"
            exc.add_note(log.read_text(encoding="utf-8", errors="replace")[-6000:])
        raise
    finally:
        await here.close()
        await there.close()
    assert_opened_off_the_loop(source)
    assert_opened_off_the_loop(target)


async def _send(host: _Host, prompt: str) -> httpx.Response:
    return await host.client.post(
        f"{_AGENT}/inbox", json={"operation_key": user_key(prompt), "content": prompt}
    )


def _replies(response: httpx.Response) -> list[str]:
    rows = _ROWS.validate_python(_OBJECT.validate_json(response.content)["items"])
    return [
        str(row["payload"])
        for row in rows
        if row["kind"] == "assistant_message" and row["status"] == "completed"
    ]


def _answered(text: str) -> Callable[[httpx.Response], bool]:
    def ready(response: httpx.Response) -> bool:
        return (
            response.status_code == 200
            and _OBJECT.validate_json(response.content)["run_status"] == "idle"
            and any(text in reply for reply in _replies(response))
        )

    return ready


async def _exchange(host: _Host, prompt: str) -> None:
    sent = await _send(host, prompt)
    assert sent.status_code == 200, sent.text
    _ = await get_when(host.client, _TIMELINE, _answered(prompt))


async def _move(host: _Host, *how: str) -> tuple[int, str]:
    """`meiva agents transfer` on `host`: its exit status and what it said."""
    command = (sys.executable, "-m", "meiva_meta_harness.cli", "agents", "transfer", str(AGENT))
    process = await asyncio.create_subprocess_exec(
        *command,
        *how,
        "--host-config",
        str(host.config),
        env=host.env(),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    async with asyncio.timeout(60):
        said, _ = await process.communicate()
    assert process.returncode is not None
    return process.returncode, said.decode(errors="replace")


async def _moved(host: _Host, *how: str) -> None:
    status, said = await _move(host, *how)
    assert status == 0, said


async def _row(host: _Host, ready: Callable[[dict[str, JsonValue]], bool]) -> dict[str, JsonValue]:
    """The Agent in `host`'s list of the whole cluster, where `node` says who has it, as soon as
    the list, which follows every change, satisfies `ready`."""

    def rows(reply: httpx.Response) -> list[dict[str, JsonValue]]:
        agents = _ROWS.validate_python(_OBJECT.validate_json(reply.content)["agents"])
        return [row for row in agents if row["agent"] == str(AGENT)]

    reply = await agent_list_when(
        host.client, lambda reply: any(ready(row) for row in rows(reply)), hosts=2
    )
    (row,) = rows(reply)
    return row


def _store_schedule(home: Path, schedule_id: int, run_at: datetime, message: str) -> None:
    with AGENT_DB.write(
        home / "state" / "agents" / str(AGENT) / "agent.db", darwin=False, timeout_s=3
    ) as conn:
        _ = insert_schedule(
            conn,
            NewSchedule(
                name="Later",
                description="",
                trigger=ScheduleTrigger(kind="at", timezone="UTC", run_at=run_at),
                action="message",
                timeout_seconds=30,
                next_fire_at=run_at,
                created_by=None,
                target_agent_uuid=str(AGENT),
                message=message,
            ),
            now=datetime.now(UTC),
            schedule_id=schedule_id,
        )


def _leave_work_behind(home: Path, workspace: Path) -> None:
    """A file in the workspace and a schedule that has not fired."""
    _ = (workspace / "data.bin").write_bytes(_BYTES)
    _store_schedule(home, 17, _DUE, "wake")


async def _assert_arrived(target: _Host, workspace: Path) -> None:
    """History, the schedule and the files are on the target, and the Agent answers there."""
    moved = target.home / workspace.relative_to(workspace.parents[1])
    assert (moved / "data.bin").read_bytes() == _BYTES
    _ = await get_when(target.client, _TIMELINE, _answered("before the move"))
    row = await _row(target, lambda row: row["node"] == _TO and bool(row.get("active_schedules")))
    assert [each["id"] for each in _ROWS.validate_python(row["active_schedules"])] == [17]
    await _exchange(target, "after the move")


async def _move_until_placing(source: _Host, target: _Host) -> asyncio.Task[tuple[int, str]]:
    """Start a move and return once the source has committed it and the target has placed all
    but the last item, the Agent's own directory."""
    last = target.home / "state" / "agents" / str(AGENT)
    _ = (target.home / HOLD_PLACE).write_text(str(last), encoding="utf-8")
    moving = asyncio.create_task(_move(source, "--to", _TO, "--message", "more room"))
    async with asyncio.timeout(30):
        while not (target.home / HELD_PLACE).exists():
            if moving.done():
                raise AssertionError(f"the move ended early: {await moving}")
            await asyncio.sleep(0.05)
    return moving


def _release(target: _Host) -> None:
    (target.home / HOLD_PLACE).unlink()
    (target.home / HELD_PLACE).unlink()


async def test_a_killed_source_stays_held_until_the_move_is_cancelled(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _cluster(tmp_path, unused_tcp_port_factory) as (source, target, workspace):
        await _exchange(source, "before the move")
        _leave_work_behind(source.home, workspace)
        moving = await _move_until_placing(source, target)

        await source.kill()
        _ = await asyncio.wait((moving,))
        _ = moving.exception()
        await target.kill()
        _release(target)
        _store_schedule(source.home, 18, datetime.now(UTC), "came due while held")
        # What a Host killed while it was sending another Agent leaves.
        unsent = target.home / "state" / "transfer" / f"out-{'c' * 32}"
        (unsent / "agent").mkdir(parents=True)
        await source.start()
        await target.start()
        assert not unsent.exists()

        _ = await _row(source, lambda row: (row["node"], row.get("moving_to")) == (_FROM, _TO))
        assert (await _send(source, "while held")).status_code != 200

        await _moved(source, "--cancel")

        _ = await _row(source, lambda row: row["node"] == _FROM and "moving_to" not in row)
        _ = await _row(target, lambda row: row["node"] == _FROM)
        assert not (target.home / workspace.relative_to(source.home)).exists()
        _ = await get_when(source.client, _TIMELINE, _answered("came due while held"))
        await _exchange(source, "after the cancel")

        # What the killed target had already placed does not stand in the way of a later move.
        await _moved(source, "--to", _TO, "--message", "again")
        await _assert_arrived(target, workspace)


async def test_a_killed_target_takes_the_agent_when_the_move_is_run_again(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _cluster(tmp_path, unused_tcp_port_factory) as (source, target, workspace):
        await _exchange(source, "before the move")
        _leave_work_behind(source.home, workspace)
        moving = await _move_until_placing(source, target)

        await target.kill()
        status, said = await moving
        assert status != 0, said
        _ = await _row(source, lambda row: (row["node"], row.get("moving_to")) == (_FROM, _TO))
        _release(target)
        await target.start()

        await _moved(source, "--to", _TO)
        _ = await _row(source, lambda row: row["node"] == _TO)
        await _assert_arrived(target, workspace)


async def test_an_agent_moved_in_the_middle_of_a_turn_goes_on_working(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _cluster(tmp_path, unused_tcp_port_factory) as (source, target, _):
        sent = await _send(source, "fixture interruptible wait")
        assert sent.status_code == 200, sent.text
        _ = await get_when(
            source.client,
            _TIMELINE,
            lambda reply: (
                reply.status_code == 200
                and _OBJECT.validate_json(reply.content)["run_status"] == "running"
            ),
        )

        # Neither Host has read this one, and by itself reads schedules every five minutes.
        _store_schedule(source.home, 18, datetime.now(UTC), "came due in the move")

        await _moved(source, "--to", _TO, "--message", "more room")

        _ = await _row(source, lambda row: row["node"] == _TO)
        # Nobody sends anything: the Agent is told it moved and takes a turn over it.
        _ = await get_when(target.client, _TIMELINE, _answered(""))
        _ = await get_when(target.client, _TIMELINE, _answered("came due in the move"))
