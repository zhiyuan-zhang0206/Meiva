from collections.abc import Awaitable, Callable, Iterator
from uuid import UUID

import pytest
from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from base.agents.messages.inbound_provenance import HUMAN_SESSION_FACT, RUNNER_SESSION_FACT
from base.api_contracts.runtime_event import MAX_SEQ
from base.api_contracts.user_delivery import (
    ClearPublicationUnread,
    PublicationReadCommand,
    PublicationReadQueued,
    PublicationReadResult,
)
from gateway.agents.to_user.publications import (
    NodePublicationReadAppState,
    NodeReadStateRouteConflictError,
    node_read_state_router,
)
from gateway.http.auth.request_principal import AuthPrincipal

_TARGET = UUID("0190a000-0000-7000-8000-000000000001")
_FORBIDDEN = UUID("0190a000-0000-7000-8000-000000000002")
_QUEUED = UUID("0190a000-0000-7000-8000-000000000003")
_MOVED = UUID("0190a000-0000-7000-8000-000000000004")
_PATH = "/api/keyed/v1/agents/{target}/user-messages/read-state"
_HEADERS = {"Idempotency-Key": "open-once", "Idempotency-Scope": "principal-v1"}
_HUMAN = {**_HEADERS, "Authorization": "Bearer user"}
_PRINCIPAL = AuthPrincipal("cluster", "administrator")
_CLEAR = {"action": "clear", "observed_revision": "9007199254740993"}
type WriteCall = tuple[UUID, AuthPrincipal, str, PublicationReadCommand]


@pytest.fixture
def read_client() -> Iterator[tuple[TestClient, list[WriteCall]]]:
    calls: list[WriteCall] = []

    async def update(
        target: UUID, principal: AuthPrincipal, key: str, command: PublicationReadCommand
    ) -> PublicationReadResult | PublicationReadQueued:
        calls.append((target, principal, key, command))
        if target == _FORBIDDEN:
            raise PermissionError("read state access denied")
        if target == _MOVED:
            raise NodeReadStateRouteConflictError("Agent owner changed. Retry this operation.")
        if target == _QUEUED:
            return PublicationReadQueued(operation_key=key)
        return PublicationReadResult(seen_id=12, manual_unread_revision=None)

    app = FastAPI()
    state = NodePublicationReadAppState()
    state.publication_read_writer = update
    app.state = state

    @app.middleware("http")
    async def authenticate(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        fact_by_auth = {
            "Bearer user": HUMAN_SESSION_FACT,
            "Bearer runner": "machine_token:runner",
            "Bearer managed-browser": RUNNER_SESSION_FACT,
        }
        fact = fact_by_auth.get(request.headers.get("Authorization", ""))
        if fact is not None:
            request.state.auth_principal = _PRINCIPAL
            request.state.source_verified_by = fact
        return await call_next(request)

    app.include_router(node_read_state_router)
    with TestClient(app) as client:
        yield client, calls


def test_credential_admission_before_dispatch(
    read_client: tuple[TestClient, list[WriteCall]],
) -> None:
    client, calls = read_client
    path = _PATH.format(target=_TARGET)
    assert client.post(path, headers=_HEADERS, json=_CLEAR).status_code == 422
    for machine in ("runner", "managed-browser"):
        headers = {**_HEADERS, "Authorization": f"Bearer {machine}"}
        assert client.post(path, headers=headers, json=_CLEAR).status_code == 403
    assert calls == []


@pytest.mark.parametrize(
    "target",
    ["42", "0190a000-0000-4000-8000-000000000001"],
)
def test_node_route_requires_uuid7(
    target: str, read_client: tuple[TestClient, list[WriteCall]]
) -> None:
    client, calls = read_client
    assert client.post(_PATH.format(target=target), headers=_HUMAN, json=_CLEAR).status_code == 422
    assert calls == []


@pytest.mark.parametrize(
    "body",
    [
        {"action": "clear", "observed_revision": 12},
        {"action": "clear", "observed_revision": "0"},
        {"action": "clear", "observed_revision": str(MAX_SEQ + 1)},
        {"action": "advance_seen", "up_to_id": 0},
        {"action": "advance_seen", "up_to_id": True},
        {"action": "advance_seen", "up_to_id": "1"},
        {"action": "advance_seen", "up_to_id": MAX_SEQ + 1},
    ],
)
def test_read_state_rejects_invalid_operands(
    body: dict[str, object], read_client: tuple[TestClient, list[WriteCall]]
) -> None:
    client, calls = read_client
    assert client.post(_PATH.format(target=_TARGET), headers=_HUMAN, json=body).status_code == 422
    assert calls == []


def test_node_route_preserves_observed_generation_and_reports_applied_state(
    read_client: tuple[TestClient, list[WriteCall]],
) -> None:
    client, calls = read_client
    result = client.post(_PATH.format(target=_TARGET), headers=_HUMAN, json=_CLEAR)
    assert result.status_code == 200
    assert result.json() == {"state": "applied", "seen_id": 12, "manual_unread_revision": None}
    assert calls == [
        (
            _TARGET,
            _PRINCIPAL,
            "open-once",
            ClearPublicationUnread(action="clear", observed_revision="9007199254740993"),
        )
    ]


def test_node_route_reports_durable_queued_acceptance_separately(
    read_client: tuple[TestClient, list[WriteCall]],
) -> None:
    client, _calls = read_client
    result = client.post(_PATH.format(target=_QUEUED), headers=_HUMAN, json=_CLEAR)
    assert result.status_code == 202
    assert result.json() == {"state": "queued", "operation_key": "open-once"}


@pytest.mark.parametrize(("target", "status"), [(_FORBIDDEN, 403), (_MOVED, 409)])
def test_node_route_reports_owner_write_refusal(
    target: UUID, status: int, read_client: tuple[TestClient, list[WriteCall]]
) -> None:
    client, _calls = read_client
    assert (
        client.post(_PATH.format(target=target), headers=_HUMAN, json=_CLEAR).status_code == status
    )
