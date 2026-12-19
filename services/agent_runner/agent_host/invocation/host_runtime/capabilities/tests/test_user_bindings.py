"""The user rows of the capability table: strict contracts, mounting and principal rules."""

from __future__ import annotations

import json
from contextlib import contextmanager
from datetime import UTC, datetime
from hashlib import sha256

import httpx
import pytest
from fastapi import Response
from pydantic import BaseModel, ValidationError

from base.api_contracts.agent_roster import RosterAgent
from base.api_contracts.web.attention import AttentionFocusIn
from base.native_process.ownership import OwnedProcess
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.bindings import (
    OPERATIONS,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.callers import (
    AgentCaller,
    DetachedShellCaller,
    ExternalCaller,
    ScheduleProcessCaller,
    UserCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.schedule_process import (
    ScheduleProcess,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.tests import (
    service_fixture,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.bindings import (
    USER_BINDINGS,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.capability import (
    UserAccess,
    UserOperations,
    invoke_user,
    user_endpoint,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.contracts import (
    UserAgentTarget,
    UserAttachmentRequest,
    UserCommandsQuery,
    UserEmpty,
    UserLabel,
    UserLiveRosterQuery,
    UserTimelineRequest,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.user.table import (
    OperationBinding,
    OperationTable,
    UserBinding,
)
from services.agent_runner.browser_http.app import create_browser_app


def _user_rows():
    return {operation.key: operation for operation in USER_BINDINGS}


def test_every_user_action_has_one_typed_row() -> None:
    actions = {
        operation.user.action
        for operation in OPERATIONS
        if operation.user is not None and operation.user.action is not None
    }
    assert {
        "timeline",
        "send",
        "activity",
        "questions",
        "answer_questions",
        "steps",
        "label",
        "workspace_document",
        "workspace_files",
        "attachment",
        "commands",
        "set_chat_visibility",
        "advance_chat_seen",
        "mark_chat_unread",
        "clear_chat_unread",
    } <= actions
    mounted = OPERATIONS.user_bindings()
    assert len(mounted) == len(actions)
    known = actions | {"cancel", "reconcile", "settle", "configure"}
    for action, (operation, binding) in mounted.items():
        assert operation.user is binding
        assert issubclass(binding.request, BaseModel)
        assert action in known
    assert sum(1 for operation in OPERATIONS if operation.user) == len(USER_BINDINGS)


def test_user_table_rejects_duplicate_action_and_route() -> None:
    binding = _user_rows()["user_timeline"].user
    assert binding is not None

    async def call(
        _service: UserOperations,
        _caller: UserCaller,
        _request: UserEmpty,
        _authorize: object | None,
    ) -> tuple[int, bytes, str]:
        raise AssertionError("drifted")

    duplicate_action = OperationBinding(
        key="dup_action",
        description="dup",
        user=UserBinding(
            request=UserEmpty,
            call=call,
            placement="scoped",
            action="timeline",
        ),
    )
    with pytest.raises(ValueError, match="Duplicate user action"):
        _ = OperationTable((_user_rows()["user_timeline"], duplicate_action))

    duplicate_path = OperationBinding(
        key="dup_path",
        description="dup",
        user=UserBinding(
            request=UserEmpty,
            call=call,
            placement="local",
            local_path="/timeline",
        ),
    )
    with pytest.raises(ValueError, match="Duplicate user route"):
        _ = OperationTable((_user_rows()["user_timeline"], duplicate_path))

    no_path = OperationBinding(
        key="no_path",
        description="drift",
        user=UserBinding(request=UserEmpty, call=call, placement="local"),
    )
    with pytest.raises(ValueError, match="needs a host-local route path"):
        _ = OperationTable((no_path,))


def test_user_contracts_are_strict() -> None:
    assert UserEmpty.model_validate_json(b"{}") == UserEmpty()
    with pytest.raises(ValidationError):
        _ = UserEmpty.model_validate_json(b'{"unexpected":true}')
    with pytest.raises(ValidationError):
        _ = UserAgentTarget.model_validate_json(b'{"agent":"not-a-uuid"}')
    with pytest.raises(ValidationError):
        _ = UserLabel.model_validate_json(
            b'{"agent":"0190a000-0000-7000-8000-000000000305","label":1}'
        )
    with pytest.raises(ValidationError):
        _ = UserCommandsQuery.model_validate_json(b'{"agent":1,"extra":true}')
    with pytest.raises(ValidationError):
        _ = UserLiveRosterQuery.model_validate_json(b'{"focus":"0"}')
    with pytest.raises(ValidationError):
        _ = UserTimelineRequest.model_validate_json(b'{"agent":"not-a-uuid"}')
    with pytest.raises(ValidationError):
        _ = UserAttachmentRequest.model_validate_json(
            b'{"agent":"0190a000-0000-7000-8000-000000000305","mode":"send"}'
        )
    with pytest.raises(ValidationError):
        _ = AttentionFocusIn.model_validate_json(b'{"client_id":"c","agent_id":null,"extra":1}')


def _agent_caller() -> AgentCaller:
    @contextmanager
    def scope():
        yield

    return AgentCaller(
        agent=service_fixture.ROOT,
        allowed=lambda _grant: True,
        require_active=lambda: None,
        authorize_source=lambda _conn: None,
        spawn_scope=scope,
    )


def _schedule_caller() -> ScheduleProcessCaller:
    process = ScheduleProcess(
        OwnedProcess(pid=4242, birth=1.0, starttime=7),
        3,
        datetime(2026, 12, 18, 10, 0, tzinfo=UTC),
    )
    return ScheduleProcessCaller(process, process.process, lambda: None)


async def test_user_binding_admits_only_an_user_principal() -> None:
    called: list[bytes] = []

    async def local_roster() -> tuple[list[tuple[RosterAgent, dict[str, object]]], list[str]]:
        called.append(b"roster")
        return [], []

    access = UserAccess(roster=local_roster)
    service = user_endpoint(access)
    operation, binding = OPERATIONS.user_bindings()["timeline"]
    operation_row = _user_rows()["user_roster"]
    roster_binding = operation_row.user
    assert roster_binding is not None

    for caller in (
        _agent_caller(),
        _schedule_caller(),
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
            None,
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
        None,
    )
    assert status == 200
    assert json.loads(body) == {"agents": []}
    assert called == [b"roster"]
    del operation, operation_row


async def test_user_session_transport_requires_authentication() -> None:
    calls: list[str] = []

    async def call_host(action: str, payload: dict[str, object]) -> Response:
        calls.append(action)
        return Response(b'{"agents":[]}', media_type="application/json")

    token = "b" * 40
    app = create_browser_app(
        call_host,
        gateway_token_digest=sha256(token.encode()).hexdigest(),
        monotonic=lambda: 0.0,
        wall_clock=lambda: 0.0,
        mint_session=lambda: "s" * 40,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        denied = await client.get("/api/agents")
        assert denied.status_code == 401
        allowed = await client.get("/api/agents", headers={"Authorization": f"Bearer {token}"})
        assert allowed.status_code == 200
    assert calls == ["roster"]
