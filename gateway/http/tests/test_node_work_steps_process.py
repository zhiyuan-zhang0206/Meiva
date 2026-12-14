import asyncio
import json
import sys
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from functools import partial
from importlib.resources import files
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from base.cluster.authority.peer_contract.tests.signing import AGENT, OTHER_AGENT
from gateway.http.tests.node_fixture import (
    GATEWAY_TOKEN,
    get_when,
    operator_key,
    serve_fixture,
    start_gateway,
    start_owner,
)
from gateway.http.tests.node_operator_fixture import configure_operator_relay, operator_grant

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_AGENT = f"/api/node/agents/{AGENT}"
_TIMELINE = f"{_AGENT}/timeline?generation=0"


def _rows(response: httpx.Response) -> list[dict[str, JsonValue]]:
    assert response.status_code == 200, response.text
    assert "fixture-provider-secret" not in response.text
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["entries"])


def _work(row: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(row.get("work_items", []))


def _calls(row: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
    return [item for item in _work(row) if item["kind"] == "agent_code"]


def _running(row: dict[str, JsonValue]) -> bool:
    return any(item.get("activity_pending") is True for item in _calls(row))


def _outputs(row: dict[str, JsonValue]) -> list[dict[str, JsonValue]]:
    return [item for item in _work(row) if item["kind"] == "code_output"]


async def _head(lines: AsyncIterator[str]) -> None:
    async for line in lines:
        if line == "event: timeline_head":
            assert await anext(lines) == 'data: {"kind":"timeline_head"}'
            return
    raise AssertionError("SSE closed before the timeline invalidation")


async def _send(client: httpx.AsyncClient, ingress: str, prompt: str) -> None:
    response = await client.post(
        f"{ingress}{_AGENT}/inbox?generation=0",
        json={"operation_key": operator_key(prompt), "content": prompt},
    )
    assert response.status_code == 200, response.text


async def _live_transition(
    client: httpx.AsyncClient, ingress: str, target: Path, *, long_work: bool
) -> None:
    count = 129 if long_work else 1
    async with client.stream("GET", f"{ingress}{_AGENT}/stream?generation=0") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        assert await anext(lines) == "event: reset"
        await _send(client, ingress, "fixture long work" if long_work else "fixture work step")
        while True:
            await _head(lines)
            response = await client.get(f"{ingress}{_TIMELINE}&order=desc&before_prior_id=latest")
            row = _rows(response)[0]
            if _running(row) and len(_outputs(row)) == count:
                _assert_live_work(response, row)
                break
        (project,) = (target / "claude-config" / "projects").iterdir()
        (project / "release-work-fixture").touch()
        while True:
            await _head(lines)
            (terminal,) = _rows(await client.get(f"{ingress}{_TIMELINE}"))
            if terminal["status"] == "completed":
                _assert_terminal_work(row, terminal)
                break


def _assert_live_work(response: httpx.Response, row: dict[str, JsonValue]) -> None:
    assert row["status"] == "running" and row["reply"] is None
    started_at = row["started_at"]
    server_now = _OBJECT.validate_json(response.content)["server_now"]
    assert isinstance(started_at, str) and isinstance(server_now, str)
    assert datetime.fromisoformat(server_now) >= datetime.fromisoformat(started_at)
    assert row.get("ended_at") is None
    assert "fixture-private-query" in str(_calls(row)[0]["payload"])


def _assert_terminal_work(live: dict[str, JsonValue], terminal: dict[str, JsonValue]) -> None:
    assert terminal["inbox_id"] == live["inbox_id"]
    assert terminal["started_at"] == live["started_at"]
    assert isinstance(terminal["ended_at"], str)
    assert [item["item_id"] for item in _work(terminal)] == [
        item["item_id"] for item in _work(live)
    ]
    assert "fixture-private-result" in str(_outputs(terminal)[0]["payload"])


def _settled(response: httpx.Response) -> bool:
    return (
        response.status_code == 200
        and len(rows := _rows(response)) == 2
        and all(row["status"] == "completed" for row in rows)
    )


def _agy_fixture(config: dict[str, JsonValue], target: Path, *, record_delayed: bool) -> Path:
    home = target / "agy-home"
    home.mkdir()
    executable = home / "agy"
    fixture = files("services.agent_runner.agent_host.invocation.provider.tests").joinpath(
        "owner_agy_cli.py"
    )
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    if record_delayed:
        (home / "delay-agy-work-record").touch()
    else:
        (home / "burst-agy-work").touch()
    (agent,) = _ROWS.validate_python(config["agents"])
    agent.update(harness="antigravity", user_delivery_mode="prefix")
    config.update(agents=[agent], antigravity=str(executable), antigravity_home=str(home))
    return home


async def _agy_state(
    client: httpx.AsyncClient,
    ingress: str,
    lines: AsyncIterator[str],
    matches: Callable[[dict[str, JsonValue]], bool],
) -> dict[str, JsonValue]:
    while True:
        await _head(lines)
        (row,) = _rows(await client.get(f"{ingress}{_TIMELINE}"))
        if matches(row):
            return row


async def _release_agy_evidence(client: httpx.AsyncClient, ingress: str, home: Path) -> None:
    for marker, release in (
        ("agy-work-call-emitted", "release-agy-work-record"),
        ("agy-work-input-recorded", "release-agy-work-planner"),
    ):
        while not (home / marker).is_file():
            await asyncio.sleep(0.025)
        await asyncio.sleep(0.6)
        (unbound,) = _rows(await client.get(f"{ingress}{_TIMELINE}"))
        assert unbound["status"] == "running" and not _work(unbound)
        (home / release).touch()


def _completed_outputs(row: dict[str, JsonValue], count: int) -> bool:
    outputs = _outputs(row)
    return len(outputs) == count and all(
        item.get("activity_pending") is not True for item in outputs
    )


async def _agy_transition(
    client: httpx.AsyncClient, ingress: str, home: Path, *, record_delayed: bool
) -> None:
    async with client.stream("GET", f"{ingress}{_AGENT}/stream?generation=0") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        assert await anext(lines) == "event: reset"
        await _send(client, ingress, "fixture agy work step")
        if record_delayed:
            await _release_agy_evidence(client, ingress, home)
        running = await _agy_state(
            client, ingress, lines, lambda row: _running(row) and bool(_outputs(row))
        )
        assert running["status"] == "running" and running["reply"] is None
        (home / "release-agy-work-result").touch()
        count = 1 if record_delayed else 3
        worked = await _agy_state(
            client,
            ingress,
            lines,
            lambda row: _completed_outputs(row, count),
        )
        assert worked["status"] == "running" and worked["reply"] is None
        assert running["inbox_id"] == worked["inbox_id"]
        (home / "release-agy-work-turn").touch()
        while True:
            await _head(lines)
            response = await client.get(f"{ingress}{_TIMELINE}")
            (terminal,) = _rows(response)
            if terminal["status"] == "completed":
                _assert_agy_terminal(worked, terminal)
                assert "fixture AGY final reply" in response.text
                return


def _assert_agy_terminal(worked: dict[str, JsonValue], terminal: dict[str, JsonValue]) -> None:
    assert terminal["inbox_id"] == worked["inbox_id"]
    assert [item["item_id"] for item in _calls(terminal)] == [
        item["item_id"] for item in _calls(worked)
    ]
    notes = [item for item in _work(terminal) if item["kind"] == "agent_chat"]
    assert any(
        item["user_facing"] is False and item["payload"] == "fixture-private-thinking"
        for item in notes
    )


@pytest.mark.parametrize(
    "provider", ["claude", "claude-long", "agy-record-first", "agy-notification-first"]
)
async def test_work_steps_use_scoped_sse_and_survive_owner_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int], provider: str
) -> None:
    source, target = (tmp_path / "source").resolve(), (tmp_path / "target").resolve()
    source.mkdir()
    target.mkdir()
    source_port, target_port, source_peer, target_peer, source_gateway, target_gateway = (
        unused_tcp_port_factory() for _ in range(6)
    )
    origin, owner = configure_operator_relay(
        source, target, source_port, target_port, source_peer, target_peer, target_peer
    )
    config = _OBJECT.validate_json(owner.read_bytes())
    config["operator_peer_grants"] = [
        operator_grant("air", ["timeline", "send"]),
        operator_grant("mini", ["timeline"]),
    ]
    delayed = provider == "agy-notification-first"
    agy_home = (
        _agy_fixture(config, target, record_delayed=delayed)
        if provider.startswith("agy-")
        else None
    )
    _ = owner.write_text(json.dumps(config))
    ingress = f"http://127.0.0.1:{source_gateway}"
    local = f"http://127.0.0.1:{target_gateway}"

    async with (
        serve_fixture(source, "origin.log", partial(start_owner, source, origin)),
        serve_fixture(
            source, "ingress.log", partial(start_gateway, source, source_gateway, source_port)
        ),
        serve_fixture(
            target, "gateway.log", partial(start_gateway, target, target_gateway, target_port)
        ),
        httpx.AsyncClient(trust_env=False, timeout=10) as client,
    ):
        _ = await get_when(
            client, f"{ingress}{_TIMELINE}", lambda response: response.status_code == 401
        )
        client.headers["Authorization"] = f"Bearer {GATEWAY_TOKEN}"
        async with serve_fixture(target, "owner.log", partial(start_owner, target, owner)):
            _ = await get_when(
                client, f"{ingress}{_TIMELINE}", lambda response: response.status_code == 200
            )
            async with asyncio.timeout(15):
                if agy_home is None:
                    await _live_transition(
                        client, ingress, target, long_work=provider == "claude-long"
                    )
                else:
                    await _agy_transition(client, ingress, agy_home, record_delayed=delayed)
            if provider == "claude":
                await _send(client, ingress, "fixture legacy work")
                before = _rows(await get_when(client, f"{ingress}{_TIMELINE}", _settled))
                assert [[item["source"] for item in _calls(row)] for row in before] == [
                    ["WebSearch"]
                ] * 2
            else:
                before = _rows(await client.get(f"{ingress}{_TIMELINE}"))

        def settled(response: httpx.Response) -> bool:
            return response.status_code == 200 and _rows(response) == before

        async with serve_fixture(target, "reopened.log", partial(start_owner, target, owner)):
            assert _rows(await get_when(client, f"{local}{_TIMELINE}", settled)) == before
            assert _rows(await get_when(client, f"{ingress}{_TIMELINE}", settled)) == before
            assert (await client.get(f"{ingress}{_AGENT}/timeline?generation=1")).status_code == 409
            assert (
                await client.get(f"{ingress}/api/node/agents/{OTHER_AGENT}/timeline?generation=0")
            ).status_code == 404
