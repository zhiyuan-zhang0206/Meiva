"""Browser HTTP tests for New Agent creation routes and validation."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from uuid import UUID

import httpx
import pytest
from fastapi import Response

from base.api_contracts.agent_contract import Harness
from base.api_contracts.host.create_agent import CreateAgentResult, CreateAgentSubmission
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app

_BEARER = "create-agent-fixture-bearer-token-123456"
_AGENT = UUID("0190a000-0000-7000-8000-000000000777")


async def test_browser_create_agent_routes_validate_and_require_auth(tmp_path: Path) -> None:
    calls: list[tuple[str, dict[str, object]]] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append((action, payload))
        if action == "create-agent-options":
            return Response(
                b'{"machines":[],"unavailable_hosts":[]}', media_type="application/json"
            )
        result = CreateAgentResult(
            agent=_AGENT,
            alias=777,
            node="mini",
            harness=Harness.CODEX,
            model="gpt-5.4",
            reasoning_effort="high",
            label="Worker",
        )
        return Response(result.model_dump_json(), status_code=201, media_type="application/json")

    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "s" * 40,
        session_db_path=tmp_path / "sessions.sqlite3",
    )
    headers = {"Authorization": f"Bearer {_BEARER}"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        assert (await client.get("/api/agents/create-options")).status_code == 401
        assert (
            await client.post(
                "/api/agents",
                json={"machine": "mini", "harness": "codex", "model": "gpt-5.4"},
            )
        ).status_code == 401

        opts = await client.get("/api/agents/create-options", headers=headers)
        assert opts.status_code == 200
        assert opts.json() == {"machines": [], "unavailable_hosts": []}

        bad = await client.post(
            "/api/agents",
            headers=headers,
            json={
                "machine": "mini",
                "harness": "codex",
                "model": "gpt-5.4",
                "label": "bad\x07label",
            },
        )
        assert bad.status_code == 422

        extra = await client.post(
            "/api/agents",
            headers=headers,
            json={
                "machine": "mini",
                "harness": "codex",
                "model": "gpt-5.4",
                "unexpected": True,
            },
        )
        assert extra.status_code == 422

        ok = await client.post(
            "/api/agents",
            headers=headers,
            json={
                "machine": "mini",
                "harness": "codex",
                "model": "gpt-5.4",
                "reasoning_effort": "high",
                "label": "  Worker  ",
            },
        )
        assert ok.status_code == 201
        assert ok.json()["alias"] == 777
        assert ok.json()["label"] == "Worker"

    assert calls[0] == ("create-agent-options", {})
    assert calls[1] == (
        "create-agent",
        {
            "machine": "mini",
            "harness": "codex",
            "model": "gpt-5.4",
            "reasoning_effort": "high",
            "label": "Worker",
        },
    )


@pytest.mark.parametrize(
    ("label", "valid"),
    [("", True), ("  ok  ", True), ("a" * 256, True), ("a" * 257, False), ("x\ny", False)],
)
def test_create_agent_submission_label_rules(label: str, valid: bool) -> None:
    if valid:
        parsed = CreateAgentSubmission(
            machine="mini", harness=Harness.CODEX, model="gpt-5.4", label=label
        )
        assert parsed.label == label.strip()
    else:
        with pytest.raises(ValueError):
            _ = CreateAgentSubmission(
                machine="mini", harness=Harness.CODEX, model="gpt-5.4", label=label
            )
