from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from base.agents.messages.inbound_provenance import HUMAN_SESSION_FACT, RUNNER_SESSION_FACT
from base.api_contracts.user_delivery import (
    ClearPublicationUnread,
    PublicationReadCommand,
    PublicationReadResult,
)
from gateway.agents.to_user.publications import node_read_state_router
from gateway.http.auth.request_principal import AuthPrincipal

_PATH = "/api/keyed/v1/agents/42/user-messages/read-state"
_HEADERS = {"Idempotency-Key": "open-once", "Idempotency-Scope": "principal-v1"}
_PRINCIPAL = AuthPrincipal("cluster", "administrator")


def test_node_route_requires_scope_and_preserves_the_observed_generation() -> None:
    calls: list[tuple[str, AuthPrincipal, str, PublicationReadCommand]] = []

    async def update(
        target: str, principal: AuthPrincipal, key: str, command: PublicationReadCommand
    ) -> PublicationReadResult:
        if target == "41":
            raise PermissionError("read state access denied")
        calls.append((target, principal, key, command))
        return PublicationReadResult(seen_id=12, manual_unread_revision=None)

    app = FastAPI()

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

    app.include_router(node_read_state_router(update))
    body = {"action": "clear", "observed_revision": "9007199254740993"}
    with TestClient(app) as client:
        assert client.post(_PATH, headers=_HEADERS, json=body).status_code == 422
        for machine in ("runner", "managed-browser"):
            machine_headers = {**_HEADERS, "Authorization": f"Bearer {machine}"}
            assert client.post(_PATH, headers=machine_headers, json=body).status_code == 403
        authenticated = {**_HEADERS, "Authorization": "Bearer user"}
        assert (
            client.post(
                _PATH, headers=authenticated, json={"action": "clear", "observed_revision": 12}
            ).status_code
            == 422
        )
        denied = client.post(_PATH.replace("42", "41"), headers=authenticated, json=body)
        assert denied.status_code == 403
        response = client.post(_PATH, headers=authenticated, json=body)

    assert response.status_code == 200
    assert response.json() == {"seen_id": 12, "manual_unread_revision": None}
    assert calls == [
        (
            "42",
            _PRINCIPAL,
            "open-once",
            ClearPublicationUnread(action="clear", observed_revision="9007199254740993"),
        )
    ]
