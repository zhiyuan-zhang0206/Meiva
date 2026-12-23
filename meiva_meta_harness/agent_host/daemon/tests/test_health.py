from __future__ import annotations

import asyncio
import json
import os

import pytest

from base.daemon import health
from base.daemon.health_schema import OK, component
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.env.health_ports import DEFAULT_PORTS, health_port
from base.paths import meiva_home
from meiva_meta_harness.agent_host.daemon.tests._health_helpers import (
    find_free_port,
    http_get,
    json_object,
)
from meiva_meta_harness.agent_host.daemon.tests.health_support import token_digest, unknown_image


@pytest.mark.asyncio
async def test_healthz_returns_200_with_json_body() -> None:
    port = find_free_port()
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, image=unknown_image()
    )
    try:
        status, body = await http_get(port, "/healthz")
        assert status == 200
        payload = json_object(body)
        assert payload["name"] == "agent_host"
        assert isinstance(payload["pid"], int)
        assert isinstance(payload["started_at"], float)
        assert payload["status"] == "ok"
        assert payload["readiness"] == "ok"
        assert payload["components"] == [{"name": "loop", "status": "ok"}]
        assert payload["degraded_reasons"] == []
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_healthz_503_when_liveness_stale() -> None:
    port = find_free_port()
    stale = health.Liveness(timeout_s=-1.0)
    server = await health.start_health_server(
        "agent_host", home=meiva_home(), port=port, liveness=stale, image=unknown_image()
    )
    try:
        status, body = await http_get(port, "/healthz")
        assert status == 503
        payload = json_object(body)
        assert payload["name"] == "agent_host"
        assert "stale_for" in payload
        assert payload["liveness"] == "stale"
        components = payload["components"]
        assert is_object_list(components) and is_object_dict(components[0])
        assert components[0]["status"] == "stale"
        assert payload["degraded_reasons"] == ["loop: stale"]
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_healthz_evaluates_component_provider_for_each_request() -> None:
    calls = 0

    def components() -> list[dict[str, object]]:
        nonlocal calls
        calls += 1
        return [component("worker", OK, progress=f"run {calls}")]

    port = find_free_port()
    server = await health.start_health_server(
        "agent_host",
        home=meiva_home(),
        port=port,
        components=components,
        extra=lambda: {"saturation": calls},
        image=unknown_image(),
    )
    try:
        _first_status, first = await http_get(port, "/healthz")
        _second_status, second = await http_get(port, "/healthz")
        assert json.loads(first)["components"][0]["progress"] == "run 1"
        assert json.loads(second)["components"][0]["progress"] == "run 2"
        assert json.loads(second)["saturation"] == 2
    finally:
        await health.stop_health_server(server)


async def _http_request(
    port: int, method: str, path: str, *, auth: str | None = None, body: bytes = b""
) -> tuple[int, bytes]:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"
    if auth is not None:
        head += f"Authorization: {auth}\r\n"
    head += f"Content-Length: {len(body)}\r\n\r\n"
    writer.write(head.encode() + body)
    await writer.drain()
    raw = await reader.read()
    writer.close()
    await writer.wait_closed()
    resp_head, _, resp_body = raw.partition(b"\r\n\r\n")
    status = int(resp_head.split(b"\r\n", 1)[0].split(b" ")[1])
    return status, resp_body


async def _ok_route(_body: bytes) -> tuple[int, bytes, str]:
    return 200, b'{"ok": true}', "application/json"


@pytest.mark.asyncio
async def test_extra_route_requires_auth_when_token_set() -> None:
    port = find_free_port()
    server = await health.start_health_server(
        "ops",
        home=meiva_home(),
        port=port,
        extra_routes={("POST", "/ops"): _ok_route},
        auth_digests=frozenset({token_digest("s3cret")}),
        image=unknown_image(),
    )
    try:
        s_none, _ = await _http_request(port, "POST", "/ops", body=b"{}")
        assert s_none == 401
        s_wrong, _ = await _http_request(port, "POST", "/ops", auth="Bearer nope", body=b"{}")
        assert s_wrong == 401
        s_ok, body = await _http_request(port, "POST", "/ops", auth="Bearer s3cret", body=b"{}")
        assert s_ok == 200
        assert json.loads(body)["ok"] is True
    finally:
        await health.stop_health_server(server)


@pytest.mark.asyncio
async def test_stop_idempotent() -> None:
    port = find_free_port()
    server = await health.start_health_server(
        "labeler", home=meiva_home(), port=port, image=unknown_image()
    )
    await health.stop_health_server(server)
    await health.stop_health_server(server)


def test_health_ports_are_isolated_from_prod_defaults() -> None:
    for name in DEFAULT_PORTS:
        override = int(os.environ.get(f"MEIVA_{name.upper()}_HEALTH_PORT", "0"))
        assert (
            health_port(name, read_field=lambda _name, raw=override: raw or None)
            != (DEFAULT_PORTS[name])
        ), f"{name} health port is not isolated from its prod default"
