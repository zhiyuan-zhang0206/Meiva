from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.external_mcp_bridge import (
    HostExternalMcpBridge,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, OTHER_AGENT

from .test_cross_host_inbox_wake import client_call, inbound, make_bridge, oauth_token

_OBJ = TypeAdapter(dict[str, object])


def _ordinary_bridge_app(tmp_path: Path) -> tuple[HostExternalMcpBridge, FastAPI, str]:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    token = "fixture-gateway-token-000000000000"  # noqa: S105
    bridge, app = make_bridge(tmp_path, node="mini", now=now, bearer_token=token)
    return bridge, app, token


def _client(app: FastAPI, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {token}"},
    )


async def _call(
    client: httpx.AsyncClient,
    name: str,
    arguments: dict[str, object],
    *,
    headers: dict[str, str] | None = None,
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        headers=headers,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
    )
    assert resp.status_code == 200, resp.text
    return _OBJ.validate_python(_OBJ.validate_json(resp.content)["result"])


async def test_bridge_self_rows_refuse_disagreed_unknown_and_ordinary_callers(
    tmp_path: Path,
) -> None:
    bridge, app, token = _ordinary_bridge_app(tmp_path)
    unknown = "01900000-0000-7000-8000-000000009999"
    cases: tuple[tuple[str, dict[str, object]], ...] = (
        ("set_label", {"label": "must not stick"}),
        ("get_inbox", {}),
        ("ack_inbox", {"inbox_ids": [1]}),
        ("display_to_user", {"content": "must not publish"}),
        ("ask", {"questions": [{"title": "must not ask"}]}),
        ("close_question", {"question_id": 1}),
        ("list_open_questions", {}),
        ("set_steps", {"goal": "must not set", "steps": [{"title": "x", "status": "pending"}]}),
    )

    def state() -> tuple[tuple[object, ...], tuple[object, ...]]:
        with bridge.open_db(read_only=True) as conn:
            host = tuple(conn.iterdump())
        with bridge.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            agent = tuple(conn.iterdump())
        return host, agent

    async with _client(app, token) as client:
        before = state()
        for name, arguments in cases:
            disagreed = await _call(
                client,
                name,
                {"caller": str(AGENT), **arguments},
                headers={"X-Meiva-Agent-UUID": str(OTHER_AGENT)},
            )
            assert disagreed["isError"] is True, name
            assert "disagrees" in str(disagreed["content"]), name
            unknown_caller = await _call(
                client,
                name,
                {"caller": unknown, **arguments},
            )
            assert unknown_caller["isError"] is True, name
            assert "Unknown caller" in str(unknown_caller["content"]), name
            ordinary = await _call(
                client,
                name,
                {"caller": str(AGENT), **arguments},
            )
            assert ordinary["isError"] is True, name
            error = "record-free home" if name in {"get_inbox", "ack_inbox"} else "own runtime"
            assert error in str(ordinary["content"]), name
        refused = await _call(client, "register_agent", {"label": "must not register"})
        assert refused["isError"] is True
        assert "user before connecting" in str(refused["content"])
        assert state() == before


def _record_free_self_app(tmp_path: Path) -> tuple[HostExternalMcpBridge, FastAPI, str]:
    now = datetime(2026, 12, 19, tzinfo=UTC)
    bridge, app = make_bridge(tmp_path, node="mini", now=now, record_free=True)
    token = oauth_token(bridge)
    return bridge, app, token


def _self_mcp_client(app: FastAPI, token: str) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://isolated",
        headers={"Authorization": f"Bearer {token}"},
    )


async def test_record_free_self_rows_label_inbox_and_publication(tmp_path: Path) -> None:
    bridge, app, token = _record_free_self_app(tmp_path)
    async with _self_mcp_client(app, token) as mcp:
        relabeled = await client_call(mcp, "set_label", {"label": " Renamed "})
        assert relabeled["isError"] is False
        label = _OBJ.validate_python(relabeled["structuredContent"])
        assert (label["agent_uuid"], label["agent_alias"], label["label"]) == (
            str(AGENT),
            405,
            "Renamed",
        )
        cleared = await client_call(mcp, "set_label", {"label": ""})
        assert _OBJ.validate_python(cleared["structuredContent"])["label"] is None

        inbox_id = inbound(bridge.writes, "self-row")
        inbox = await client_call(mcp, "get_inbox", {})
        messages = TypeAdapter(list[dict[str, object]]).validate_python(
            _OBJ.validate_python(inbox["structuredContent"])["messages"]
        )
        assert [message["id"] for message in messages] == [inbox_id]
        assert "self-row" in str(messages[0]["content"])
        ack = await client_call(mcp, "ack_inbox", {"inbox_ids": [inbox_id]})
        assert _OBJ.validate_python(ack["structuredContent"])["acked"] == 1
        drained = await client_call(mcp, "get_inbox", {})
        assert _OBJ.validate_python(drained["structuredContent"])["messages"] == []

        args: dict[str, object] = {
            "content": "Done",
            "suggestions": ["Next"],
            "operation_key": "self-row-publish",
        }
        published = await client_call(mcp, "display_to_user", args)
        assert published["isError"] is False
        wire = _OBJ.validate_python(published["structuredContent"])
        assert (wire["agent_uuid"], wire["content"], wire["suggestions"]) == (
            str(AGENT),
            "Done",
            ["Next"],
        )
        assert isinstance(wire["id"], int) and wire["display_id"] == wire["id"]
        replayed = await client_call(mcp, "display_to_user", args)
        assert replayed["structuredContent"] == published["structuredContent"]

        response = await mcp.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 99,
                "method": "tools/call",
                "params": {"name": "register_agent", "arguments": {"label": "Nope"}},
            },
        )
        registered = _OBJ.validate_python(_OBJ.validate_json(response.content)["result"])
        assert registered["isError"] is True
        assert "user before connecting" in str(registered["content"])


async def test_record_free_self_rows_questions_and_steps(tmp_path: Path) -> None:
    _bridge, app, token = _record_free_self_app(tmp_path)
    async with _self_mcp_client(app, token) as mcp:
        asked = await client_call(
            mcp,
            "ask",
            {
                "questions": [
                    {
                        "title": "Pick one",
                        "type": "single_select",
                        "options": [{"id": "a", "label": "A"}],
                    },
                    {"title": "Comment"},
                ],
                "operation_key": "self-row-ask",
            },
        )
        assert asked["isError"] is False
        asked_data = _OBJ.validate_python(asked["structuredContent"])
        ids = TypeAdapter(list[int]).validate_python(asked_data["question_ids"])
        assert len(ids) == 2 and asked_data["operation_key"] == "self-row-ask"
        open_questions = await client_call(mcp, "list_open_questions", {})
        rows = TypeAdapter(list[dict[str, object]]).validate_python(
            _OBJ.validate_python(open_questions["structuredContent"])["questions"]
        )
        assert [row["id"] for row in rows] == ids
        closed = await client_call(mcp, "close_question", {"question_id": ids[0]})
        assert _OBJ.validate_python(closed["structuredContent"])["closed"] is True
        remaining = await client_call(mcp, "list_open_questions", {})
        rows = TypeAdapter(list[dict[str, object]]).validate_python(
            _OBJ.validate_python(remaining["structuredContent"])["questions"]
        )
        assert [row["id"] for row in rows] == [ids[1]]

        steps = await client_call(
            mcp,
            "set_steps",
            {
                "goal": "Ship the self rows",
                "steps": [{"title": "Wire rows", "status": "in_progress"}],
            },
        )
        assert steps["isError"] is False
        step_data = _OBJ.validate_python(steps["structuredContent"])
        assert step_data["goal"] == "Ship the self rows"
        assert len(TypeAdapter(list[dict[str, object]]).validate_python(step_data["steps"])) == 1
        cleared_steps = await client_call(mcp, "set_steps", {"steps": []})
        cleared_data = _OBJ.validate_python(cleared_steps["structuredContent"])
        assert cleared_data["goal"] is None and cleared_data["steps"] == []


async def test_status_of_a_cloud_agent_gives_its_last_contact(tmp_path: Path) -> None:
    _bridge, app, token = _record_free_self_app(tmp_path)
    unobserved = {
        "uuid": str(AGENT),
        "alias": 405,
        "label": None,
        "status": "unavailable",
        "working": False,
        "active": False,
        "liveness": "unavailable",
    }
    async with _self_mcp_client(app, token) as mcp:
        # A read names no caller, so it is no contact.
        for _ in range(2):
            status = await _call(mcp, "get_status", {"agent": str(AGENT)})
            assert status["structuredContent"] == unobserved
        assert (await client_call(mcp, "get_inbox", {}))["isError"] is False
        status = await _call(mcp, "get_status", {"agent": str(AGENT)})
        assert status["structuredContent"] == {
            **unobserved,
            "last_seen_at": "2026-12-19T00:00:00Z",
        }
