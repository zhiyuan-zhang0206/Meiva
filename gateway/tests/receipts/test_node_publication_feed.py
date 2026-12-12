from collections.abc import Awaitable, Callable

from fastapi import FastAPI, Request, Response
from fastapi.testclient import TestClient

from base.agents.messages.inbound_provenance import HUMAN_SESSION_FACT, RUNNER_SESSION_FACT
from base.api_contracts.user_delivery import UserDeliveryMode
from base.cluster.authority.peer_contract.publication_feed import PublicationFeedQuery
from gateway.agents.to_user.publications import (
    UserMessageFeed,
    node_publication_feed_router,
)
from gateway.http.auth.request_principal import AuthPrincipal

_PRINCIPAL = AuthPrincipal("cluster", "administrator")
_TARGET = "0190a000-0000-7000-8000-000000000042"
_PATH = f"/api/agents/{_TARGET}/user-messages"


def test_node_feed_keeps_the_authenticated_target_and_page_selection() -> None:
    calls: list[tuple[str, AuthPrincipal, PublicationFeedQuery]] = []

    async def read(
        target: str, principal: AuthPrincipal, query: PublicationFeedQuery
    ) -> UserMessageFeed:
        calls.append((target, principal, query))
        return UserMessageFeed(mode=UserDeliveryMode.SDK, seen_id=17, items=[])

    app = FastAPI()

    @app.middleware("http")
    async def auth(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        fact = request.headers.get("X-Authenticated-Fixture")
        if fact is not None:
            request.state.auth_principal = _PRINCIPAL
            request.state.source_verified_by = fact
        return await call_next(request)

    app.include_router(node_publication_feed_router(read))
    with TestClient(app) as client:
        assert client.get(_PATH).status_code == 401
        for fact in ("machine_token:runner", RUNNER_SESSION_FACT):
            response = client.get(_PATH, headers={"X-Authenticated-Fixture": fact})
            assert response.status_code == 403
        assert calls == []
        result = client.get(
            _PATH,
            params={"pending": "true", "after_id": 9, "limit": 3, "newest": "true"},
            headers={"X-Authenticated-Fixture": HUMAN_SESSION_FACT},
        )

    assert result.status_code == 200
    assert result.json() == {"mode": "sdk", "seen_id": 17, "items": []}
    assert calls == [(_TARGET, _PRINCIPAL, PublicationFeedQuery(True, 9, 3, True))]
