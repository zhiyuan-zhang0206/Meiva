from __future__ import annotations

import asyncio
import base64
import hashlib
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.agents.to_user.steps.model import EMPTY_STEPS, AgentSteps, merge_step_timestamps
from base.api_contracts.conversation.chat.user_delivery import parse_set_steps
from base.api_contracts.host.agents.agent_roster import (
    AgentDirectoryPage,
    AgentDirectoryQuery,
    AgentDirectoryRow,
)
from base.api_contracts.host.capabilities.agent.self_capability import (
    INBOX_MESSAGE_EVENT_TYPE,
    InboxMessageEvent,
)
from base.host.boundary.json_values import is_object_list
from mmhr.browser_http.external_mcp import (
    AuthConfig,
    EventHub,
    McpAuthService,
    McpService,
    OAuthClientInfo,
    SubscriptionTarget,
    Wakeability,
    create_external_mcp_router,
)
from mmhr.browser_http.external_mcp.protocol import McpToolContext

from ._capability_fakes import capability_tools

OBJ = TypeAdapter(dict[str, object])
ROWS = TypeAdapter(list[dict[str, object]])
TEST_TOKEN = "fixture-" + hashlib.sha256(b"unit-fixture-token").hexdigest()


def fixture_agent_uuid(alias: int) -> str:
    return f"0190a000-0000-7000-8000-{alias:012x}"


TEST_TOKEN_DIGEST = hashlib.sha256(TEST_TOKEN.encode("ascii")).hexdigest()


def resolve_public(_host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


def _require_thread() -> None:
    """The real store opens the Host database, which must not happen on the event loop."""
    try:
        _ = asyncio.get_running_loop()
    except RuntimeError:
        return
    raise AssertionError("the OAuth store was used on the event loop")


class MemoryOAuthStore:
    def __init__(self) -> None:
        self.full = False
        self.clients: dict[str, OAuthClientInfo] = {}
        self.codes: dict[str, tuple[str, str, str, str, str, float, bool]] = {}
        self.tokens: dict[str, tuple[str, str, str, float, bool]] = {}

    def register_client(
        self, client_id: str, client_name: str, redirect_uris: tuple[str, ...], now: str
    ) -> OAuthClientInfo | None:
        _require_thread()
        del now
        if self.full:
            return None
        info = OAuthClientInfo(
            client_id=client_id, client_name=client_name, redirect_uris=redirect_uris
        )
        self.clients[client_id] = info
        return info

    def get_client(self, client_id: str) -> OAuthClientInfo | None:
        _require_thread()
        return self.clients.get(client_id)

    def assign_client_agent(self, client_id: str, agent_uuid: str) -> bool:
        _require_thread()
        client = self.clients.get(client_id)
        if client is None or client.agent_uuid not in {None, agent_uuid}:
            return False
        self.clients[client_id] = replace(client, agent_uuid=agent_uuid)
        return True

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
        _require_thread()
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
        _require_thread()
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
        _require_thread()
        del now
        self.tokens[token_hash] = (token_kind, client_id, scope, expires_at, False)

    def verify_token(
        self, *, token_hash: str, token_kind: str, now_ts: float
    ) -> tuple[str, str] | None:
        _require_thread()
        rec = self.tokens.get(token_hash)
        if rec is None:
            return None
        kind, cid, scope, exp, revoked = rec
        return None if (revoked or kind != token_kind or exp <= now_ts) else (cid, scope)

    def revoke_token(self, *, token_hash: str) -> None:
        _require_thread()
        rec = self.tokens.get(token_hash)
        if rec is not None:
            kind, cid, scope, exp, _ = rec
            self.tokens[token_hash] = (kind, cid, scope, exp, True)


class MemoryBackend:
    def __init__(self, hub: EventHub, oauth: MemoryOAuthStore) -> None:
        self.hub = hub
        self.oauth = oauth
        self.directory_reads: list[tuple[AgentDirectoryQuery, str | None]] = []
        self.subs: list[dict[str, object]] = []
        self.contacts: list[str] = []
        self.peer_calls: list[tuple[str, dict[str, object]]] = []
        self.agents_by_uuid: dict[str, dict[str, object]] = {}
        self.labels: dict[str, str] = {}
        self.questions: dict[int, dict[str, object]] = {}
        self.next_question_id = 1
        self.work_steps: list[dict[str, object]] = []
        self.steps_by_agent: dict[str, AgentSteps] = {}

    def oauth_headers(
        self, agent_uuid: str, wakeability: Wakeability = Wakeability.WAKEABLE
    ) -> dict[str, str]:
        client_id = f"fixture-client-{len(self.oauth.clients)}"
        token = f"fixture-access-{client_id}"
        self.oauth.clients[client_id] = OAuthClientInfo(
            client_id, "Test Client", (), agent_uuid, wakeability
        )
        digest = hashlib.sha256(token.encode()).hexdigest()
        expires_at = (self.hub.clock() + timedelta(days=2)).timestamp()
        self.oauth.tokens[digest] = ("access", client_id, "mcp:cluster", expires_at, False)
        return {"Authorization": f"Bearer {token}"}

    def _require_agent(self, agent_uuid: str) -> dict[str, object]:
        rec = self.agents_by_uuid.get(agent_uuid)
        if rec is None:
            raise LookupError(f"Unknown agent UUID {agent_uuid}")
        return rec

    async def provision_agent(self, label: str) -> dict[str, object]:
        alias = len(self.agents_by_uuid) + 1
        uid = fixture_agent_uuid(alias)
        row: dict[str, object] = {"alias": alias, "uuid": uid, "label": label}
        self.agents_by_uuid[uid] = row
        self.labels[uid] = label
        return dict(row)

    async def caller_exists(self, agent_uuid: str) -> bool:
        return agent_uuid == "u-305" or agent_uuid in self.agents_by_uuid

    async def has_mcp_inbox(self, agent_uuid: str) -> bool:
        return agent_uuid in self.agents_by_uuid

    async def record_contact(self, agent_uuid: str) -> None:
        self.contacts.append(agent_uuid)

    async def set_label(self, agent_uuid: str, label: str) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        rec["label"] = label
        self.labels[agent_uuid] = label
        return {"agent_alias": rec["alias"], "agent_uuid": agent_uuid, "label": label}

    async def get_inbox(
        self, agent_uuid: str, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        del unread_only, after_id, limit
        _ = self._require_agent(agent_uuid)
        return [
            {
                "id": 1,
                "from_principal": "user",
                "from_alias": None,
                "content": "hi",
                "created_at": None,
                "operation_key": "op",
                "delivery": "steer",
                "quote": None,
            }
        ]

    async def ack_inbox(self, agent_uuid: str, inbox_ids: Sequence[int]) -> int:
        _ = self._require_agent(agent_uuid)
        return len(inbox_ids)

    def _to_target(
        self, s: Mapping[str, object], default_types: tuple[str, ...]
    ) -> SubscriptionTarget:
        raw_types = s.get("event_types")
        event_types = (
            tuple(t for t in raw_types if isinstance(t, str))
            if is_object_list(raw_types)
            else default_types
        )
        return SubscriptionTarget(
            str(s["id"]),
            str(s["agent_uuid"]),
            event_types,
            str(s["delivery_mode"]),
            None if s["webhook_url"] is None else str(s["webhook_url"]),
            None if s["hmac_secret"] is None else str(s["hmac_secret"]),
            None if s.get("expires_at") is None else str(s["expires_at"]),
            None if s.get("prev_hmac_secret") is None else str(s["prev_hmac_secret"]),
            None if s.get("prev_secret_until") is None else str(s["prev_secret_until"]),
        )

    async def display_to_user(
        self,
        agent_uuid: str,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        payload: dict[str, object] = {
            "id": 77,
            "display_id": 77,
            "agent_alias": rec["alias"],
            "agent_uuid": agent_uuid,
            "content": content,
            "suggestions": list(suggestions or ()),
            "inbox_id": inbox_id,
            "operation_key": operation_key,
            "created_at": self.hub.clock().isoformat(),
            "read_at": None,
        }
        targets = [
            self._to_target(s, ("agent_reply",)) for s in self.subs if s["agent_uuid"] == agent_uuid
        ]
        _ = await self.hub.publish("agent_reply", agent_uuid, payload, targets)
        return payload

    async def deliver_inbox(
        self,
        agent_uuid: str,
        content: str,
        *,
        from_principal: str = "user",
        from_alias: int | None = None,
        inbox_id: int = 1,
        created_at: str = "2026-12-15T12:00:00Z",
        delivery: str = "steer",
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        payload = InboxMessageEvent.model_validate(
            {
                "inbox_id": inbox_id,
                "agent_uuid": agent_uuid,
                "agent_alias": rec["alias"],
                "from_principal": from_principal,
                "from_alias": from_alias,
                "content": content,
                "created_at": created_at,
                "delivery": delivery,
            }
        ).model_dump(mode="json")
        targets = [
            self._to_target(s, ("inbox.message_received",))
            for s in self.subs
            if s["agent_uuid"] in {agent_uuid, "*"}
        ]
        _ = await self.hub.publish(INBOX_MESSAGE_EVENT_TYPE, agent_uuid, payload, targets)
        return payload

    async def ask(
        self,
        agent_uuid: str,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        ids: list[int] = []
        for q in questions:
            qid = self.next_question_id
            self.next_question_id += 1
            row: dict[str, object] = {
                "id": qid,
                "created_at": self.hub.clock().isoformat(),
                "title": q["title"],
                "content": q.get("content"),
                "question": q["question"],
            }
            self.questions[qid] = {
                "agent_uuid": agent_uuid,
                "agent_alias": rec["alias"],
                "status": "open",
                "row": row,
            }
            ids.append(qid)
        return {
            "agent_alias": rec["alias"],
            "agent_uuid": agent_uuid,
            "question_ids": ids,
            "operation_key": operation_key,
        }

    async def close_question(self, agent_uuid: str, question_id: int) -> dict[str, object]:
        rec_agent = self._require_agent(agent_uuid)
        rec = self.questions.get(question_id)
        if rec is None or rec["agent_uuid"] != agent_uuid:
            raise LookupError(f"Unknown question {question_id}")
        rec["status"] = "closed"
        return {
            "agent_alias": rec_agent["alias"],
            "agent_uuid": agent_uuid,
            "question_id": question_id,
            "closed": True,
        }

    async def list_open_questions(self, agent_uuid: str) -> list[dict[str, object]]:
        _ = self._require_agent(agent_uuid)
        return [
            OBJ.validate_python(q["row"])
            for q in self.questions.values()
            if q["agent_uuid"] == agent_uuid and q["status"] == "open"
        ]

    async def set_steps(
        self,
        agent_uuid: str,
        steps: Sequence[Mapping[str, object]],
        *,
        goal: str | None = None,
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        request = parse_set_steps(goal, list(steps))
        now = self.hub.clock().astimezone(UTC)
        if not request.steps:
            updated = EMPTY_STEPS
        else:
            previous = self.steps_by_agent.get(agent_uuid, EMPTY_STEPS)
            merged = merge_step_timestamps(previous.steps, request.steps, now=now)
            updated = AgentSteps(goal=request.goal, steps=merged, updated_at=now)
        self.steps_by_agent[agent_uuid] = updated
        snapshot = updated.to_snapshot()
        return {
            "agent_alias": rec["alias"],
            "agent_uuid": agent_uuid,
            **snapshot.model_dump(mode="json"),
        }

    async def report_work_steps(
        self,
        agent_uuid: str,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        resolved_key = turn_key or (
            f"inbox:{inbox_id}" if inbox_id is not None else f"display:{display_id}"
        )
        self.work_steps.append(
            {
                "agent_uuid": agent_uuid,
                "turn_key": resolved_key,
                "inbox_id": inbox_id,
                "display_id": display_id,
                "steps": [dict(s) for s in steps],
            }
        )
        return {
            "agent_alias": rec["alias"],
            "agent_uuid": agent_uuid,
            "turn_key": resolved_key,
            "upserted": len(steps),
            "inbox_id": inbox_id,
            "display_id": display_id,
        }

    async def directory_reply(
        self, query: AgentDirectoryQuery, context: McpToolContext
    ) -> AgentDirectoryPage[int]:
        self.directory_reads.append((query, context.principal))
        return AgentDirectoryPage[int](
            unavailable_hosts=(),
            agents=(AgentDirectoryRow(uuid="u-305", alias=305, label="Lead"),),
            next_cursor=None,
            total=1,
        )

    def record_peer_call(self, name: str, fields: dict[str, object]) -> None:
        self.peer_calls.append((name, dict(fields)))

    async def create_subscription(
        self,
        agent_uuid: str,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
        *,
        client_id: str,
        subscription_id: str | None = None,
        expires_at: str | None = None,
        prev_secret_until: str | None = None,
    ) -> dict[str, object]:
        rec = self._require_agent(agent_uuid)
        sub_id = subscription_id or f"sub-{len(self.subs) + 1}"
        existing = next((s for s in self.subs if s["id"] == sub_id), None)
        prev_secret: str | None = None
        effective_prev_until: str | None = None
        now_iso = self.hub.clock().astimezone(UTC).isoformat().replace("+00:00", "Z")
        if existing is not None:
            old_secret = existing.get("hmac_secret")
            old_prev = existing.get("prev_hmac_secret")
            old_prev_until = existing.get("prev_secret_until")
            if isinstance(old_secret, str) and old_secret != hmac_secret and prev_secret_until:
                prev_secret = old_secret
                effective_prev_until = prev_secret_until
            elif (
                old_secret == hmac_secret
                and isinstance(old_prev, str)
                and isinstance(old_prev_until, str)
                and old_prev_until > now_iso
            ):
                prev_secret = old_prev
                effective_prev_until = old_prev_until
            self.subs = [s for s in self.subs if s["id"] != sub_id]
        sub: dict[str, object] = {
            "id": sub_id,
            "client_id": client_id,
            "agent_uuid": agent_uuid,
            "agent_alias": rec["alias"],
            "event_types": list(event_types),
            "delivery_mode": delivery_mode,
            "webhook_url": webhook_url,
            "hmac_secret": hmac_secret,
            "expires_at": expires_at,
            "prev_hmac_secret": prev_secret,
            "prev_secret_until": effective_prev_until,
        }
        self.subs.append(sub)
        return sub

    async def delete_subscription(self, subscription_id: str) -> bool:
        before = len(self.subs)
        self.subs = [s for s in self.subs if s["id"] != subscription_id]
        return len(self.subs) < before


async def _instant_sleep(_seconds: float) -> None:
    await asyncio.sleep(0)


def make_unit_app(
    *,
    webhook_transport: httpx.MockTransport | None = None,
    sleep: Callable[[float], Awaitable[None]] = _instant_sleep,
    allow_fake_ip_webhooks: bool = False,
    resolve_host: Callable[[str], tuple[str, ...]] = resolve_public,
) -> tuple[FastAPI, list[datetime], MemoryBackend]:
    now_box = [datetime(2026, 12, 15, 12, 0, tzinfo=UTC)]
    secrets_iter = iter(f"fixture-tok-{i:03d}-test-secret" for i in range(1, 100))
    http_client = (
        None
        if webhook_transport is None
        else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
    )
    hub_tokens = iter(f"hub-tok-{i:012d}" for i in range(1, 200))
    hub = EventHub(
        clock=lambda: now_box[0],
        http_client=http_client,
        allow_loopback_webhooks=True,
        allow_fake_ip_webhooks=allow_fake_ip_webhooks,
        resolve_host=resolve_host,
        sleep=sleep,
        retry_base_s=0.01,
        mint_secret=lambda: next(hub_tokens),
    )
    store = MemoryOAuthStore()
    backend = MemoryBackend(hub, store)
    hub.on_gone = backend.delete_subscription
    auth = McpAuthService(
        AuthConfig(TEST_TOKEN_DIGEST, lambda: now_box[0], lambda: next(secrets_iter)),
        store,
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(
                backend,
                tools=capability_tools(backend),
                hub=hub,
                allow_loopback_webhooks=True,
                allow_fake_ip_webhooks=allow_fake_ip_webhooks,
                resolve_host=resolve_host,
            ),
            hub,
        )
    )
    return app, now_box, backend


async def call_tool(
    client: httpx.AsyncClient,
    rpc_id: int,
    name: str,
    arguments: Mapping[str, object],
    headers: dict[str, str],
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": dict(arguments)},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    return OBJ.validate_python(resp.json()["result"])


async def init_session(client: httpx.AsyncClient, hdrs: dict[str, str]) -> dict[str, str]:
    init = await client.post(
        "/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"}, headers=hdrs
    )
    assert OBJ.validate_python(init.json()["result"])["protocolVersion"] == "2025-03-26"
    session_id = init.headers["mcp-session-id"]
    assert session_id.startswith("fixture-tok-")
    assert "Mcp-Session-Id" in init.headers["access-control-expose-headers"]
    return {**hdrs, "Mcp-Session-Id": session_id}


async def issue_oauth_tokens(
    client: httpx.AsyncClient, agent_uuid: str | None = None
) -> tuple[str, str, str, str]:
    reg = await client.post(
        "/oauth/register",
        json={
            "client_name": "Claude Duet",
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    )
    client_id = str(OBJ.validate_python(reg.json())["client_id"])
    verifier = "fixture-verifier-0123456789abcdef0123456789abcdef"
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .decode("ascii")
        .rstrip("=")
    )
    resource_uri = "https://net.ts.net/mcp"
    data = {
        "client_id": client_id,
        "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "scope": "mcp:cluster",
        "state": "s1",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "resource": resource_uri,
        "gateway_token": TEST_TOKEN,
        "decision": "approve",
    }
    if agent_uuid is not None:
        data["agent_uuid"] = agent_uuid
    ok = await client.post(
        "/oauth/authorize",
        data=data,
        follow_redirects=False,
    )
    code = parse_qs(urlparse(ok.headers["location"]).query)["code"][0]
    tok = await client.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
            "code_verifier": verifier,
            "resource": resource_uri,
        },
    )
    assert tok.status_code == 200
    tok_json = OBJ.validate_python(tok.json())
    return client_id, str(tok_json["access_token"]), str(tok_json["refresh_token"]), resource_uri
