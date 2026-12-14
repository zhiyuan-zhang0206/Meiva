import asyncio
import json
from collections.abc import AsyncIterator, Callable
from functools import partial
from pathlib import Path

import httpx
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
    assert "fixture-private-query" not in response.text
    assert "fixture-private-result" not in response.text
    return _ROWS.validate_python(_OBJECT.validate_json(response.content)["entries"])


def _expected(status: str) -> list[dict[str, str]]:
    return [{"id": "1", "name": "Web search", "status": status}]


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


async def _live_transition(client: httpx.AsyncClient, ingress: str, target: Path) -> None:
    async with client.stream("GET", f"{ingress}{_AGENT}/stream?generation=0") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        assert await anext(lines) == "event: reset"
        await _send(client, ingress, "fixture work step")
        while True:
            await _head(lines)
            row = _rows(await client.get(f"{ingress}{_TIMELINE}"))[0]
            if row.get("work_steps") == _expected("running"):
                assert row["status"] == "running" and row["reply"] is None
                break
        (project,) = (target / "claude-config" / "projects").iterdir()
        (project / "release-work-fixture").touch()
        while True:
            await _head(lines)
            (terminal,) = _rows(await client.get(f"{ingress}{_TIMELINE}"))
            if terminal["status"] == "completed":
                assert terminal["inbox_id"] == row["inbox_id"]
                assert terminal["work_steps"] == _expected("completed")
                break


def _settled(response: httpx.Response) -> bool:
    return (
        response.status_code == 200
        and len(rows := _rows(response)) == 2
        and all(row["status"] == "completed" for row in rows)
    )


async def test_work_steps_use_scoped_sse_and_survive_owner_restart(
    tmp_path: Path, unused_tcp_port_factory: Callable[[], int]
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
                await _live_transition(client, ingress, target)
            await _send(client, ingress, "fixture legacy work")
            before = _rows(await get_when(client, f"{ingress}{_TIMELINE}", _settled))
            assert [row.get("work_steps") for row in before] == [_expected("completed")] * 2
        async with serve_fixture(target, "reopened.log", partial(start_owner, target, owner)):
            assert _rows(await get_when(client, f"{local}{_TIMELINE}", _settled)) == before
            assert _rows(await get_when(client, f"{ingress}{_TIMELINE}", _settled)) == before
            assert (await client.get(f"{ingress}{_AGENT}/timeline?generation=1")).status_code == 409
            assert (
                await client.get(f"{ingress}/api/node/agents/{OTHER_AGENT}/timeline?generation=0")
            ).status_code == 404
