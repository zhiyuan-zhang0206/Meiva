"""The user rows of the capability table: strict contracts, mounting and principal rules."""

from __future__ import annotations

import json
from hashlib import sha256
from pathlib import Path

import httpx
from fastapi import Response

from base.api_contracts.host.agent_roster import RosterAgent
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.bindings import OPERATIONS
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.callers import (
    AgentCaller,
    DetachedShellCaller,
    ExternalCaller,
    ScheduleProcessCaller,
    UserCaller,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.tests import service_fixture
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.bindings import (
    USER_BINDINGS,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    invoke_user,
    user_endpoint,
)
from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.tests.door_fakes import signed_in_web


def _user_rows():
    return {operation.key: operation for operation in USER_BINDINGS}


def _agent_caller() -> AgentCaller:
    return AgentCaller(
        agent=service_fixture.ROOT,
    )


async def test_user_binding_admits_only_an_user_principal() -> None:
    called: list[bytes] = []

    async def local_roster() -> list[tuple[RosterAgent, dict[str, object]]]:
        called.append(b"roster")
        return []

    access = UserAccess(roster=local_roster)
    service = user_endpoint(access)
    operation, binding = OPERATIONS.user_bindings()["timeline"]
    operation_row = _user_rows()["user_roster"]
    roster_binding = operation_row.user
    assert roster_binding is not None

    for caller in (
        _agent_caller(),
        ScheduleProcessCaller(),
        DetachedShellCaller(None, None),
        ExternalCaller(None),
        ExternalCaller("0190a000-0000-7000-8000-000000000001"),
    ):
        status, body, _ = await invoke_user(
            service,
            caller,
            binding.action,
            binding.request,
            binding.call,
            b'{"agent":"not-a-uuid"}',
        )
        assert status == 403
        assert json.loads(body) == {"error": "user principal required"}
    assert called == []

    admitted = UserCaller("mini")
    status, body, _ = await invoke_user(
        service,
        admitted,
        None,
        roster_binding.request,
        roster_binding.call,
        b"{}",
    )
    assert status == 200
    assert json.loads(body) == {"agents": [], "unavailable_hosts": []}
    assert called == [b"roster"]
    del operation, operation_row


async def test_user_session_transport_requires_authentication(tmp_path: Path) -> None:
    calls: list[str] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append(action)
        return Response(b'{"agents":[]}', media_type="application/json")

    token = "b" * 40
    app = build_browser_fastapi_app(
        call_host,
        gateway_token_digest=sha256(token.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "s" * 40,
        session_db_path=tmp_path / "sessions.sqlite3",
        admit=signed_in_web(),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        denied = await client.get("/api/agents")
        assert denied.status_code == 401
        allowed = await client.get("/api/agents", headers={"Authorization": f"Bearer {token}"})
        assert allowed.status_code == 200
    assert calls == ["roster"]
