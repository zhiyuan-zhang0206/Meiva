from hashlib import sha256

import httpx

from meiva_meta_harness.browser_http.app import build_browser_fastapi_app
from meiva_meta_harness.browser_http.contracts.session import AuthAck, AuthCheck, BrowserError
from meiva_meta_harness.browser_http.server import local_route_caller

_ORIGIN = "http://127.0.0.1:8280"
_BEARER = "fixture-browser-bearer"


async def test_browser_session_replies_and_http_errors_use_owned_envelopes() -> None:
    app = build_browser_fastapi_app(
        local_route_caller({}),
        gateway_token_digest=sha256(_BEARER.encode()).hexdigest(),
        browser_origins=(_ORIGIN,),
        monotonic=lambda: 10,
        wall_clock=lambda: 10,
        mint_session=lambda: "s" * 43,
    )
    headers = {"X-Meiva-Browser-Origin": _ORIGIN, "Origin": _ORIGIN}
    async with httpx.AsyncClient(
        base_url=_ORIGIN, transport=httpx.ASGITransport(app=app), headers=headers
    ) as client:
        denied = await client.get("/api/commands")
        assert denied.status_code == 401
        assert BrowserError.model_validate_json(denied.content).error

        login = await client.post("/api/auth/login", headers={"Authorization": f"Bearer {_BEARER}"})
        assert login.status_code == 200 and AuthAck.model_validate_json(login.content).ok
        check = await client.get("/api/auth/check")
        assert AuthCheck.model_validate_json(check.content).authenticated

        unavailable = await client.get("/api/commands")
        assert unavailable.status_code == 503
        assert BrowserError.model_validate_json(unavailable.content).error

        inbox = "/api/agents/0190a000-0000-7000-8000-000000000001/inbox"
        invalid = await client.post(inbox, json={"content": "Missing operation key"})
        assert invalid.status_code == 422
        assert invalid.headers["X-Meiva-Inbox-Disposition"] == "rejected-before-admission"
        assert BrowserError.model_validate_json(invalid.content).error

        logout = await client.post("/api/auth/logout")
        assert logout.status_code == 200 and AuthAck.model_validate_json(logout.content).ok
        check = await client.get("/api/auth/check")
        assert not AuthCheck.model_validate_json(check.content).authenticated
