"""A refresh token is worth one new pair, also when two requests bring it at the same time."""

from __future__ import annotations

import asyncio
import threading
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256

import httpx
from fastapi import FastAPI

from meiva_meta_harness.browser_http.external_mcp import AuthConfig, McpAuthService

from ._fakes import TEST_TOKEN_DIGEST, MemoryOAuthStore

_NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
_REFRESH = "fixture-refresh"
_REFRESH_KIND = "refresh"


class _MeetingStore(MemoryOAuthStore):
    """Holds a check until a second one is made too, as far as the service lets that happen."""

    def __init__(self) -> None:
        super().__init__()
        self._both_checked = threading.Barrier(2)

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None:
        verified = super().verify_token(token_hash=token_hash, token_kind=token_kind, now_ts=now_ts)
        # It breaks when the other request waits for this one, as it should.
        with suppress(threading.BrokenBarrierError):
            _ = self._both_checked.wait(timeout=0.5)
        return verified


async def _nobody(_agent_uuid: str) -> bool:
    return False


async def test_two_requests_cannot_both_redeem_one_refresh_token() -> None:
    store = _MeetingStore()
    await asyncio.to_thread(
        store.store_token,
        token_hash=sha256(_REFRESH.encode()).hexdigest(),
        token_kind=_REFRESH_KIND,
        client_id="fixture-client",
        scope="mcp:cluster",
        expires_at=_NOW.timestamp() + 60,
        now=_NOW.isoformat(),
    )
    minted = iter(f"fixture-minted-{number}" for number in range(8))
    auth = McpAuthService(AuthConfig(TEST_TOKEN_DIGEST, lambda: _NOW, lambda: next(minted)), store)
    app = FastAPI()
    app.include_router(auth.build_router(_nobody))
    params = {"grant_type": "refresh_token", "refresh_token": _REFRESH}
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        replies = await asyncio.gather(
            *(client.post("/oauth/token", data=params) for _ in range(2))
        )
    assert sorted(reply.status_code for reply in replies) == [200, 400]
    refused = next(reply for reply in replies if reply.status_code == 400)
    assert refused.json() == {"error": "invalid_grant"}
