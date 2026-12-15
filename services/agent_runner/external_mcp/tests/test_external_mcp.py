from __future__ import annotations

import base64
import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastapi import FastAPI
from pydantic import TypeAdapter

from services.agent_runner.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    OAuthClientInfo,
    SubscriptionTarget,
    create_external_mcp_router,
    sign_webhook_payload,
    validate_webhook_url,
)

_OBJ = TypeAdapter(dict[str, object])
_ROWS = TypeAdapter(list[dict[str, object]])
_TOKEN = hashlib.sha256(b"unit-fixture-token").hexdigest()
_TOKEN_DIGEST = hashlib.sha256(_TOKEN.encode("ascii")).hexdigest()


def _resolve_public(_host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


class _MemoryOAuthStore:
    def __init__(self) -> None:
        self.clients: dict[str, OAuthClientInfo] = {}
        self.codes: dict[str, tuple[str, str, str, str, str, float, bool]] = {}
        self.tokens: dict[str, tuple[str, str, str, float, bool]] = {}

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo:
        del now
        info = OAuthClientInfo(
            client_id=client_id, client_name=client_name, redirect_uris=redirect_uris
        )
        self.clients[client_id] = info
        return info

    def get_client(self, client_id: str) -> OAuthClientInfo | None:
        return self.clients.get(client_id)

    def issue_auth_code(
        self,
        *,
        code_hash: str,
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
        scope: str,
        expires_at: float,
    ) -> None:
        self.codes[code_hash] = (
            client_id,
            redirect_uri,
            code_challenge,
            code_challenge_method,
            scope,
            expires_at,
            False,
        )

    def consume_auth_code(
        self, *, code_hash: str, client_id: str, redirect_uri: str, now_ts: float
    ) -> tuple[str, str, str] | None:
        rec = self.codes.get(code_hash)
        if rec is None:
            return None
        cid, ruri, chall, meth, scope, exp, used = rec
        if used or exp <= now_ts or cid != client_id or ruri != redirect_uri:
            return None
        self.codes[code_hash] = (cid, ruri, chall, meth, scope, exp, True)
        return chall, meth, scope

    def store_token(
        self,
        *,
        token_hash: str,
        token_kind: str,
        client_id: str,
        scope: str,
        expires_at: float,
        now: str,
    ) -> None:
        del now
        self.tokens[token_hash] = (token_kind, client_id, scope, expires_at, False)

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None:
        rec = self.tokens.get(token_hash)
        if rec is None:
            return None
        kind, cid, scope, exp, revoked = rec
        if revoked or kind != token_kind or exp <= now_ts:
            return None
        return cid, scope

    def revoke_token(self, *, token_hash: str) -> None:
        rec = self.tokens.get(token_hash)
        if rec is not None:
            kind, cid, scope, exp, _ = rec
            self.tokens[token_hash] = (kind, cid, scope, exp, True)


class _MemoryBackend:
    def __init__(self, hub: EventHub) -> None:
        self.hub = hub
        self.subs: list[dict[str, object]] = []
        self.spawned: list[dict[str, object]] = []

    async def claim_identity(
        self, client_name: str, label: str | None, harness: str
    ) -> dict[str, object]:
        return {
            "alias": 9001,
            "uuid": "u-9001",
            "client_name": client_name,
            "label": label or client_name,
            "harness": harness,
        }

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        del agent_alias, unread_only, after_id, limit
        return [{"id": 1, "content": "hi"}]

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int:
        del agent_alias
        return len(inbox_ids)

    async def post_reply(
        self, agent_alias: int, content: str, inbox_id: int | None
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "agent_alias": agent_alias,
            "content": content,
            "inbox_id": inbox_id,
        }
        targets = [
            SubscriptionTarget(
                "s1",
                "u-9001",
                ("agent_reply",),
                str(s["delivery_mode"]),
                str(s["webhook_url"]),
                str(s["hmac_secret"]),
            )
            for s in self.subs
        ]
        _ = await self.hub.publish("agent_reply", "u-9001", payload, targets)
        return payload

    async def list_agents(self) -> list[dict[str, object]]:
        return [{"alias": 405, "kind": "cluster"}, {"alias": 9001, "kind": "external"}]

    async def get_status(self, target: int | str) -> dict[str, object]:
        return {"agent": target, "status": "idling"}

    async def get_last_message(self, target: int | str) -> dict[str, object]:
        return {"agent": target, "text": "ok"}

    async def send_message(
        self, to: int | str, content: str, *, from_alias: int | None, operation_key: str | None
    ) -> dict[str, object]:
        return {
            "to": to,
            "content": content,
            "from_alias": from_alias,
            "operation_key": operation_key,
        }

    async def spawn_agent(self, params: Mapping[str, object]) -> dict[str, object]:
        self.spawned.append(dict(params))
        return {
            "alias": 406,
            "model": params.get("model"),
            "harness": params.get("harness", "antigravity"),
        }

    async def interrupt_agent(self, target: int | str) -> dict[str, object]:
        return {"agent": target, "interrupted": False}

    async def create_subscription(
        self,
        agent_alias: int,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
    ) -> dict[str, object]:
        sub: dict[str, object] = {
            "id": "sub-1",
            "agent_alias": agent_alias,
            "event_types": list(event_types),
            "delivery_mode": delivery_mode,
            "webhook_url": webhook_url,
            "hmac_secret": hmac_secret,
        }
        self.subs.append(sub)
        return sub

    async def list_subscriptions(self, agent_alias: int | None) -> list[dict[str, object]]:
        del agent_alias
        return list(self.subs)

    async def delete_subscription(self, subscription_id: str) -> bool:
        before = len(self.subs)
        self.subs = [s for s in self.subs if s["id"] != subscription_id]
        return len(self.subs) < before

    async def poll_events(
        self, agent_alias: int | None, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        del agent_alias
        return [e.to_wire() for e in self.hub.poll_since(None, after_id=after_id, limit=limit)]


def _make_unit_app(
    *, webhook_transport: httpx.MockTransport | None = None
) -> tuple[FastAPI, list[datetime], _MemoryBackend]:
    now_box = [datetime(2026, 12, 15, 12, 0, tzinfo=UTC)]
    secrets_iter = iter(f"tok-{i:024d}" for i in range(1, 50))
    http_client = (
        None
        if webhook_transport is None
        else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
    )
    hub = EventHub(clock=lambda: now_box[0], http_client=http_client, allow_loopback_webhooks=True)
    backend = _MemoryBackend(hub)
    store = _MemoryOAuthStore()
    auth = McpAuthService(
        AuthConfig(_TOKEN_DIGEST, lambda: now_box[0], lambda: next(secrets_iter)), store
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(backend, allow_loopback_webhooks=True, resolve_host=_resolve_public),
            hub,
        )
    )
    return app, now_box, backend


async def test_mcp_rpc_events_and_sse_unit() -> None:
    captured: list[tuple[dict[str, str], bytes]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured.append((dict(req.headers), req.content))
        return httpx.Response(202)

    app, _now, backend = _make_unit_app(webhook_transport=httpx.MockTransport(handler))
    hdrs = {"Authorization": f"Bearer {_TOKEN}"}
    secret = hashlib.sha256(b"unit-hmac").hexdigest()
    async with httpx.AsyncClient(
        base_url="https://mini.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        unauth = await client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "ping"})
        assert (
            unauth.status_code == 401 and "resource_metadata" in unauth.headers["www-authenticate"]
        )

        init = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=hdrs
        )
        assert _OBJ.validate_python(init.json()["result"])["protocolVersion"] == "2025-03-26"

        tools = await client.post(
            "/mcp", json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, headers=hdrs
        )
        names = {t["name"] for t in _ROWS.validate_python(tools.json()["result"]["tools"])}
        assert "spawn_agent" in names and "claim_identity" in names

        _ = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "spawn_agent", "arguments": {"model": "gemini-4-hydrogen"}},
            },
            headers=hdrs,
        )
        assert backend.spawned == [{"model": "gemini-4-hydrogen"}]

        _ = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "events/subscribe",
                "params": {
                    "agent_alias": 9001,
                    "event_types": ["agent_reply"],
                    "delivery_mode": "webhook",
                    "webhook_url": "https://hooks.example.com/cb",
                    "hmac_secret": secret,
                },
            },
            headers=hdrs,
        )
        _ = await client.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "post_reply",
                    "arguments": {"agent_alias": 9001, "content": "ok"},
                },
            },
            headers=hdrs,
        )
        assert len(captured) == 1
        req_hdrs, body = captured[0]
        assert req_hdrs["x-meiva-signature"] == sign_webhook_payload(
            secret, req_hdrs["x-meiva-timestamp"], body
        )

        sse = await client.get("/mcp?agent_uuid=u-9001&once=1", headers=hdrs)
        assert sse.status_code == 200 and "event: message" in sse.text


async def test_oauth_pkce_dcr_and_token_rotation_unit() -> None:
    app, now_box, _backend = _make_unit_app()
    async with httpx.AsyncClient(
        base_url="https://net.ts.net", transport=httpx.ASGITransport(app=app)
    ) as client:
        assert (await client.get("/.well-known/oauth-protected-resource")).json()[
            "resource"
        ] == "https://net.ts.net/mcp"
        reg = await client.post(
            "/oauth/register",
            json={"client_name": "ChatGPT Dot", "redirect_uris": ["https://chatgpt.com/cb"]},
        )
        client_id = str(_OBJ.validate_python(reg.json())["client_id"])
        verifier = "verifier-0123456789abcdef0123456789abcdef"
        challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .decode("ascii")
            .rstrip("=")
        )

        consent = await client.get(
            "/oauth/authorize",
            params={
                "client_id": client_id,
                "redirect_uri": "https://chatgpt.com/cb",
                "response_type": "code",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
        )
        assert consent.status_code == 200 and "ChatGPT Dot" in consent.text

        bad = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://chatgpt.com/cb",
                "scope": "mcp:cluster",
                "state": "s1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "gateway_token": "wrong",
                "decision": "approve",
            },
            follow_redirects=False,
        )
        assert bad.status_code == 401

        ok = await client.post(
            "/oauth/authorize",
            data={
                "client_id": client_id,
                "redirect_uri": "https://chatgpt.com/cb",
                "scope": "mcp:cluster",
                "state": "s1",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "gateway_token": _TOKEN,
                "decision": "approve",
            },
            follow_redirects=False,
        )
        code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
        tok = await client.post(
            "/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": code,
                "redirect_uri": "https://chatgpt.com/cb",
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        access = str(_OBJ.validate_python(tok.json())["access_token"])
        refresh = str(_OBJ.validate_python(tok.json())["refresh_token"])

        ping = await client.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 9, "method": "ping"},
            headers={"Authorization": f"Bearer {access}"},
        )
        assert ping.status_code == 200 and ping.json()["result"] == {}

        now_box[0] = now_box[0] + timedelta(minutes=5)
        refreshed = await client.post(
            "/oauth/token",
            data={"grant_type": "refresh_token", "client_id": client_id, "refresh_token": refresh},
        )
        assert (
            refreshed.status_code == 200
            and _OBJ.validate_python(refreshed.json())["access_token"] != access
        )


def test_webhook_ssrf_validation() -> None:
    for url in (
        "http://example.com/h",
        "https://127.0.0.1/h",
        "https://10.0.0.1/h",
        "https://169.254.169.254/h",
        "https://[::1]/h",
    ):
        with pytest.raises(ValueError, match=r"forbidden|https"):
            _ = validate_webhook_url(url)
    with pytest.raises(ValueError, match="forbidden"):
        _ = validate_webhook_url(
            "https://internal.local/h", resolve_host=lambda _h: ("192.168.1.5",)
        )
    assert (
        validate_webhook_url("https://hooks.example.com/h", resolve_host=_resolve_public)
        == "https://hooks.example.com/h"
    )
