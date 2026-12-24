"""Inherited memory across two real Host processes: the parent on `mini`, its child on `air`."""

import asyncio
import os
import time
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

import httpx
import psutil
from pydantic import JsonValue, TypeAdapter

from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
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

_OBJECT: TypeAdapter[dict[str, JsonValue]] = TypeAdapter(dict[str, JsonValue])
_ROWS: TypeAdapter[list[dict[str, JsonValue]]] = TypeAdapter(list[dict[str, JsonValue]])

_ROOT = AGENT
_CHILD = OTHER_AGENT
_ROOT_MEMORY = "ROOT-INHERIT-TOKEN: always answer in haiku."
_FROM, _TO = "mini", "air"
_ROOT_ROUTE = f"/api/agents/{_ROOT}"
_CHILD_ROUTE = f"/api/agents/{_CHILD}"
_TIMELINE = f"{_CHILD_ROUTE}/timeline?limit=256"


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

    async def close(self) -> None:
        if self.process is not None and self.process.returncode is None:
            self.orphans += self._children()
            self.process.terminate()
            try:
                _ = await asyncio.wait_for(self.process.wait(), 10)
            except TimeoutError:
                self.process.kill()
        for orphan in self.orphans:
            with suppress(psutil.NoSuchProcess):
                orphan.kill()
        await self.client.aclose()


@asynccontextmanager
async def _cluster(tmp_path: Path, port: Callable[[], int]) -> AsyncGenerator[tuple[_Host, _Host]]:
    """`mini` runs ROOT with an `INHERIT.md` in its workspace; `air` runs CHILD; both peers."""
    mini_home, air_home = tmp_path.resolve() / _FROM, tmp_path.resolve() / _TO
    mini_home.mkdir()
    air_home.mkdir()
    ports = [port() for _ in range(6)]
    air_config, mini_config = configure_user_relay(
        air_home, mini_home, ports[0], ports[1], ports[2], ports[3], ports[3]
    )
    root_workspace = mini_home / "workspaces" / "root"
    (root_workspace / "memory").mkdir(parents=True)
    _ = (root_workspace / "memory" / "INHERIT.md").write_text(
        f"---\ntitle: root memory\n---\n\n{_ROOT_MEMORY}\n", encoding="utf-8"
    )
    child_workspace = air_home / "workspaces" / "child"
    child_workspace.mkdir(parents=True)
    for home, config, agent, workspace in (
        (mini_home, mini_config, _ROOT, root_workspace),
        (air_home, air_config, _CHILD, child_workspace),
    ):
        document = read_node_document(home, config)
        document["agents"] = [{"agent": str(agent), "workspace": str(workspace), "activate": True}]
        save_node_config(home, config, document)
    mini, air = _Host(mini_home, mini_config, ports[4]), _Host(air_home, air_config, ports[5])
    try:
        yield mini, air
    except BaseException as exc:
        for host in (mini, air):
            log = host.home / "host.log"
            exc.add_note(log.read_text(encoding="utf-8", errors="replace")[-6000:])
            if (host_log := host.home / "logs" / "host.jsonl").is_file():
                exc.add_note(host_log.read_text(encoding="utf-8", errors="replace")[-6000:])
        raise
    finally:
        await mini.close()
        await air.close()


def _items(reply: httpx.Response) -> list[dict[str, JsonValue]]:
    assert reply.status_code == 200, reply.text
    return _ROWS.validate_python(_OBJECT.validate_json(reply.content)["items"])


def _notices(reply: httpx.Response) -> list[str]:
    return [
        str(item["payload"])
        for item in _items(reply)
        if item["kind"] == "system_note" and item.get("note_type") == "platform_notice"
    ]


def _has_notice(reply: httpx.Response, text: str) -> bool:
    return reply.status_code == 200 and any(text in notice for notice in _notices(reply))


def _replies(reply: httpx.Response) -> list[str]:
    return [
        str(item["payload"])
        for item in _items(reply)
        if item["kind"] == "assistant_message" and item["status"] == "completed"
    ]


def _answered(reply: httpx.Response, text: str) -> bool:
    return reply.status_code == 200 and any(text in row for row in _replies(reply))


def _transcripts(home: Path) -> str:
    return "".join(
        path.read_text(encoding="utf-8", errors="replace")
        for path in (home / ".claude" / "projects").glob("*/*.jsonl")
    )


async def _nest(host: _Host, parent: UUID | str | Path | None) -> httpx.Response:
    return await host.client.post(
        f"{_CHILD_ROUTE}/nest",
        json={"nested_under": None if parent is None else str(parent)},
    )


async def _chat(host: _Host, text: str) -> None:
    sent = await host.client.post(
        f"{_CHILD_ROUTE}/inbox", json={"operation_key": user_key(text), "content": text}
    )
    assert sent.status_code == 200, sent.text


async def test_a_nest_across_hosts_tells_the_agent_and_its_next_window_reads_the_memory(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _cluster(tmp_path, unused_tcp_port_factory) as (mini, air):
        await mini.start()
        await air.start()
        reply = await _nest(air, _ROOT)
        assert reply.status_code == 200, reply.text
        assert _OBJECT.validate_json(reply.content)["nested_under"] == str(_ROOT)

        page = await get_when(
            air.client, _TIMELINE, lambda reply: _has_notice(reply, "nested you under")
        )
        notices = _notices(page)
        assert len(notices) == 1
        assert _ROOT_MEMORY in notices[0]
        assert f"{_ROOT}" in notices[0] and "on Host mini" in notices[0]
        assert _OBJECT.validate_json(page.content)["run_status"] == "idle"
        assert _transcripts(air.home) == ""

        await _chat(air, "hello")
        _ = await get_when(air.client, _TIMELINE, lambda reply: _answered(reply, "hello"))
        transcript = _transcripts(air.home)
        assert _ROOT_MEMORY in transcript
        assert len(_notices(await air.client.get(_TIMELINE))) == 1


async def test_a_parent_on_a_silent_host_is_named_and_its_memory_arrives_at_the_next_turn(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
) -> None:
    async with _cluster(tmp_path, unused_tcp_port_factory) as (mini, air):
        await air.start()
        started = time.monotonic()
        reply = await _nest(air, _ROOT)
        assert reply.status_code == 200, reply.text
        assert time.monotonic() - started < 9.0  # timing-guard: only catches a hang

        page = await get_when(
            air.client, _TIMELINE, lambda reply: _has_notice(reply, "did not answer")
        )
        (missing,) = _notices(page)
        assert str(_ROOT) in missing and "did not answer" in missing
        assert _ROOT_MEMORY not in missing
        assert _OBJECT.validate_json(page.content)["run_status"] == "idle"
        assert _transcripts(air.home) == ""

        await mini.start()
        _ = await agent_list_when(
            air.client,
            lambda reply: (
                reply.status_code == 200
                and any(
                    row.get("agent") == str(_ROOT)
                    for row in _ROWS.validate_python(_OBJECT.validate_json(reply.content)["agents"])
                )
            ),
            hosts=2,
        )
        await _chat(air, "hello")
        page = await get_when(
            air.client,
            _TIMELINE,
            lambda reply: _has_notice(reply, "available now") and _answered(reply, "hello"),
        )
        notices = _notices(page)
        assert len(notices) == 2
        assert "available now" in notices[1] and _ROOT_MEMORY in notices[1]
        assert _ROOT_MEMORY in _transcripts(air.home)

        await _chat(air, "again")
        _ = await get_when(air.client, _TIMELINE, lambda reply: _answered(reply, "again"))
        assert len(_notices(await air.client.get(_TIMELINE))) == 2
