import asyncio
import sys
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from functools import partial
from importlib.resources import files
from itertools import pairwise
from pathlib import Path

import httpx
import pytest
from pydantic import JsonValue, TypeAdapter

from mmhr.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT
from mmhr.domain.timeline.visibility import evaluate_assistant_payload_visibility
from tests.integration.browser_http.node_fixture import (
    HOST_TOKEN,
    get_when,
    lease_fixture_ports,
    read_node_document,
    save_node_config,
    serve_fixture,
    start_host,
    user_key,
)
from tests.integration.browser_http.node_user_fixture import configure_user_relay

_OBJECT = TypeAdapter(dict[str, JsonValue])
_ROWS = TypeAdapter(list[dict[str, JsonValue]])
_AGENT = f"/api/agents/{AGENT}"
_TIMELINE = f"{_AGENT}/timeline?limit=256"
_AGY_MARKERS = {
    "agy-record-first": "burst-agy-work",
    "agy-notification-first": "delay-agy-work-record",
    "agy-message-joins": "join-agy-work",
}


def _page(response: httpx.Response) -> dict[str, JsonValue]:
    assert response.status_code == 200, response.text
    assert "fixture-provider-secret" not in response.text
    return _OBJECT.validate_json(response.content)


def _items(response: httpx.Response) -> list[dict[str, JsonValue]]:
    return _ROWS.validate_python(_page(response)["items"])


def _calls(items: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    return [item for item in items if item["kind"] == "tool_call"]


def _outputs(items: list[dict[str, JsonValue]]) -> list[dict[str, JsonValue]]:
    return [item for item in items if item["kind"] == "tool_call_output"]


def _running(items: list[dict[str, JsonValue]]) -> bool:
    """A call is written, and its output runs in the row right after it."""
    return any(
        (call["kind"], call["status"], output["kind"], output["status"])
        == ("tool_call", "completed", "tool_call_output", "streaming")
        for call, output in pairwise(items)
    )


async def _wait_event(lines: AsyncIterator[str]) -> tuple[str, dict[str, JsonValue]]:
    name = ""
    async for line in lines:
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        if line.startswith("data: ") and name in (
            "item_upsert",
            "item_delta",
            "run_state",
            "resync",
        ):
            return name, _OBJECT.validate_json(line.removeprefix("data: "))
    raise AssertionError("SSE closed before a Timeline v4 event")


async def _send(client: httpx.AsyncClient, ingress: str, prompt: str) -> None:
    response = await client.post(
        f"{ingress}{_AGENT}/inbox",
        json={"operation_key": user_key(prompt), "content": prompt},
    )
    assert response.status_code == 200, response.text


async def _live_transition(client: httpx.AsyncClient, ingress: str, target: Path) -> None:
    async with client.stream("GET", f"{ingress}{_AGENT}/stream?after_rev=0") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        await _send(client, ingress, "fixture work step")
        preview: dict[str, dict[str, JsonValue]] = {}
        items = await _wait_preview(lines, preview, _running)
        page = _page(await client.get(f"{ingress}{_TIMELINE}"))
        _assert_live_work(page, items)
        assert not _calls(_ROWS.validate_python(page["items"]))
        (project,) = (target / ".claude" / "projects").iterdir()
        (project / "release-work-fixture").touch()
        while True:
            _ = await _wait_event(lines)
            page = _page(await client.get(f"{ingress}{_TIMELINE}"))
            terminal = _ROWS.validate_python(page["items"])
            if page["run_status"] == "idle" and any(
                item["kind"] == "assistant_message" and item["status"] == "completed"
                for item in terminal
            ):
                _assert_terminal_work(terminal)
                break


def _assert_live_work(page: dict[str, JsonValue], items: list[dict[str, JsonValue]]) -> None:
    assert page["run_status"] == "running"
    calls = _calls(items)
    assert calls
    started_at = calls[0]["started_at"]
    server_now = page["server_now"]
    assert isinstance(started_at, str) and isinstance(server_now, str)
    assert datetime.fromisoformat(server_now) >= datetime.fromisoformat(started_at)
    assert "fixture-private-query" in str(calls[0]["payload"])


def _assert_terminal_work(terminal: list[dict[str, JsonValue]]) -> None:
    assert _calls(terminal)
    outputs = _outputs(terminal)
    assert outputs
    assert any("fixture-private-result" in str(item["payload"]) for item in outputs)


def _vis(item: dict[str, JsonValue]) -> tuple[str, bool]:
    meta = item.get("meta")
    reply_mode = meta.get("reply_mode") if isinstance(meta, dict) else None
    non_human = meta.get("non_human_wake") if isinstance(meta, dict) else False
    explicit = meta.get("explicit_visibility") if isinstance(meta, dict) else False
    source = item.get("source")
    payload = item.get("payload")
    if not isinstance(payload, str):
        return "", False
    vis = evaluate_assistant_payload_visibility(
        payload,
        reply_mode=reply_mode if reply_mode in ("naive", "prefix", "bridge") else None,
        non_human_wake=bool(non_human),
        explicit_visibility=bool(explicit),
        source=source if isinstance(source, str) else None,
    )
    return vis.display_text, vis.user_facing


def _settled(response: httpx.Response) -> bool:
    if response.status_code != 200:
        return False
    page = _page(response)
    items = _ROWS.validate_python(page["items"])
    users = [item for item in items if item["kind"] == "user_message"]
    replies = [item for item in items if item["kind"] == "assistant_message" and _vis(item)[1]]
    return page["run_status"] == "idle" and len(users) == 2 and len(replies) >= 2


def _agy_fixture(config: dict[str, object], target: Path, provider: str) -> Path:
    home = target / "agy-home"
    home.mkdir()
    executable = home / "agy"
    fixture = files("mmhr.agent_host.invocation.provider.tests").joinpath("host_agy_cli.py")
    _ = executable.write_text(f"#!{sys.executable}\n{fixture.read_text(encoding='utf-8')}")
    executable.chmod(0o700)
    (target / _AGY_MARKERS[provider]).touch()
    (agent,) = _ROWS.validate_python(config["agents"])
    agent.update(harness="antigravity")
    config.update(agents=[agent], antigravity=str(executable))
    return target


async def _wait_preview(
    lines: AsyncIterator[str],
    preview: dict[str, dict[str, JsonValue]],
    matches: Callable[[list[dict[str, JsonValue]]], bool],
) -> list[dict[str, JsonValue]]:
    while True:
        event, frame = await _wait_event(lines)
        item = frame.get("item")
        if event != "item_upsert" or not isinstance(item, dict):
            continue
        item_id = item.get("item_id")
        if not isinstance(item_id, str) or not item_id.startswith("preview:"):
            continue
        preview[item_id] = item
        items = sorted(preview.values(), key=_seq)
        if matches(items):
            return items


async def _release_agy_evidence(client: httpx.AsyncClient, ingress: str, home: Path) -> None:
    for marker, release in (
        ("agy-work-call-emitted", "release-agy-work-record"),
        ("agy-work-input-recorded", "release-agy-work-planner"),
    ):
        while not (home / marker).is_file():
            await asyncio.sleep(0.025)
        await asyncio.sleep(0.6)
        page = _page(await client.get(f"{ingress}{_TIMELINE}"))
        items = _ROWS.validate_python(page["items"])
        assert page["run_status"] == "running" and not _calls(items)
        (home / release).touch()


def _completed_outputs(items: list[dict[str, JsonValue]], count: int) -> bool:
    outputs = _outputs(items)
    return len(outputs) >= count and all(item["status"] == "completed" for item in outputs)


async def _agy_transition(
    client: httpx.AsyncClient, ingress: str, home: Path, provider: str
) -> None:
    async with client.stream("GET", f"{ingress}{_AGENT}/stream?after_rev=0") as stream:
        assert stream.status_code == 200
        lines = stream.aiter_lines()
        await _send(client, ingress, "fixture agy work step")
        if provider == "agy-notification-first":
            await _release_agy_evidence(client, ingress, home)
        preview: dict[str, dict[str, JsonValue]] = {}
        _ = await _wait_preview(lines, preview, _running)
        running = _page(await client.get(f"{ingress}{_TIMELINE}"))
        assert running["run_status"] == "running"
        assert not _calls(_ROWS.validate_python(running["items"]))
        (home / "release-agy-work-result").touch()
        count = 3 if provider == "agy-record-first" else 1
        _ = await _wait_preview(lines, preview, lambda items: _completed_outputs(items, count))
        worked = _page(await client.get(f"{ingress}{_TIMELINE}"))
        assert worked["run_status"] == "running"
        assert not _outputs(_ROWS.validate_python(worked["items"]))
        if provider == "agy-message-joins":
            while not (home / "agy-work-joinable").is_file():
                await asyncio.sleep(0.025)
            await _send(client, ingress, "fixture joined message")
        (home / "release-agy-work-turn").touch()
        await _wait_agy_terminal(client, ingress, lines)


def _assert_messages_lead(items: list[dict[str, JsonValue]], provider: str) -> None:
    """Each message stands before the output it led to and after the output it came in behind."""
    marks = ["fixture agy work step", "fixture-private-thinking", "fixture-private-result"]
    if provider == "agy-message-joins":
        marks += ["fixture note before the joined message", "fixture joined message"]
    marks.append("fixture AGY final reply")
    rows = [str(item["payload"]) for item in sorted(items, key=_seq)]
    places = [next(n for n, row in enumerate(rows) if mark in row) for mark in marks]
    assert places == sorted(places), rows


def _seq(item: dict[str, JsonValue]) -> int:
    seq = item["seq"]
    assert isinstance(seq, (int, str))
    return int(seq)


@pytest.mark.parametrize("provider", ["claude", *_AGY_MARKERS])
async def test_work_steps_use_scoped_sse_and_survive_host_restart(
    tmp_path: Path, provider: str
) -> None:
    source, target = (tmp_path / "source").resolve(), (tmp_path / "target").resolve()
    source.mkdir()
    target.mkdir()
    source_port, target_port, source_peer, target_peer, source_gateway, target_gateway = (
        lease_fixture_ports(6)
    )
    origin, host = configure_user_relay(
        source, target, source_port, target_port, source_peer, target_peer, target_peer
    )
    config = read_node_document(target, host)
    agy_home = _agy_fixture(config, target, provider) if provider in _AGY_MARKERS else None
    save_node_config(target, host, config)
    ingress = f"http://127.0.0.1:{source_gateway}"
    local = f"http://127.0.0.1:{target_gateway}"
    receiver = partial(start_host, target, host, browser_port=target_gateway)

    async with (
        serve_fixture(
            source, "origin.log", partial(start_host, source, origin, browser_port=source_gateway)
        ),
        httpx.AsyncClient(trust_env=False, timeout=10) as client,
    ):
        _ = await get_when(
            client, f"{ingress}{_TIMELINE}", lambda response: response.status_code == 401
        )
        client.headers["Authorization"] = f"Bearer {HOST_TOKEN}"
        async with serve_fixture(target, "host.log", receiver):
            _ = await get_when(
                client, f"{ingress}{_TIMELINE}", lambda response: response.status_code == 200
            )
            async with asyncio.timeout(15):
                if agy_home is None:
                    await _live_transition(client, ingress, target)
                else:
                    await _agy_transition(client, ingress, agy_home, provider)
            if provider == "claude":
                await _send(client, ingress, "fixture legacy work")
                before = _items(await get_when(client, f"{ingress}{_TIMELINE}", _settled))
                assert any(item["source"] == "WebSearch" for item in _calls(before))
            elif agy_home is not None:
                before = _items(await get_when(client, f"{ingress}{_TIMELINE}", _agy_recorded))
                _assert_messages_lead(before, provider)
            else:
                before = _items(await client.get(f"{ingress}{_TIMELINE}"))

        def settled(response: httpx.Response) -> bool:
            return response.status_code == 200 and _items(response) == before

        async with serve_fixture(target, "reopened.log", receiver):
            assert _items(await get_when(client, f"{local}{_TIMELINE}", settled)) == before
            assert _items(await get_when(client, f"{ingress}{_TIMELINE}", settled)) == before
            assert (
                await client.get(f"{ingress}/api/agents/{OTHER_AGENT}/timeline")
            ).status_code == 404


def _agy_recorded(response: httpx.Response) -> bool:
    """The turn reads as over before its record replaces the rows seen live."""
    return any(
        "fixture AGY final reply" in str(item["payload"])
        and str(item["turn_id"]).startswith("antigravity:")
        for item in _items(response)
    )


async def _wait_agy_terminal(
    client: httpx.AsyncClient, ingress: str, lines: AsyncIterator[str]
) -> None:
    while True:
        _ = await _wait_event(lines)
        page = _page(await client.get(f"{ingress}{_TIMELINE}"))
        terminal = _ROWS.validate_python(page["items"])
        if page["run_status"] == "idle" and any(
            item["kind"] == "assistant_message"
            and "fixture AGY final reply" in str(item["payload"])
            for item in terminal
        ):
            notes = [
                item
                for item in terminal
                if item["kind"] == "assistant_message" and _vis(item)[1] is False
            ]
            assert any(_vis(item)[0] == "fixture-private-thinking" for item in notes)
            return
