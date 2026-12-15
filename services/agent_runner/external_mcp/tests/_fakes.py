from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

import httpx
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
)

OBJ = TypeAdapter(dict[str, object])
ROWS = TypeAdapter(list[dict[str, object]])
TEST_TOKEN = "fixture-" + hashlib.sha256(b"unit-fixture-token").hexdigest()
TEST_TOKEN_DIGEST = hashlib.sha256(TEST_TOKEN.encode("ascii")).hexdigest()


def resolve_public(_host: str) -> tuple[str, ...]:
    return ("93.184.216.34",)


class MemoryOAuthStore:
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
        return None if (revoked or kind != token_kind or exp <= now_ts) else (cid, scope)

    def revoke_token(self, *, token_hash: str) -> None:
        rec = self.tokens.get(token_hash)
        if rec is not None:
            kind, cid, scope, exp, _ = rec
            self.tokens[token_hash] = (kind, cid, scope, exp, True)


def _matches_agent_filters(
    row: Mapping[str, object],
    *,
    exact: Mapping[str, object | None],
    before_alias: int | None,
    query: str | None,
) -> bool:
    for field, expected in exact.items():
        if expected is not None and row[field] != expected:
            return False
    if before_alias is not None and int(str(row["alias"])) >= before_alias:
        return False
    if query:
        q = query.lower()
        return q in str(row["label"]).lower() or query == str(row["alias"])
    return True


class MemoryBackend:
    def __init__(self, hub: EventHub) -> None:
        self.hub = hub
        self.subs: list[dict[str, object]] = []
        self.spawned: list[dict[str, object]] = []
        self.labels: dict[int, str] = {9001: "initial-role"}
        self.questions: dict[int, dict[str, object]] = {}
        self.next_question_id = 1
        self.schedules: dict[int, dict[str, object]] = {
            1: {"id": 1, "name": "nightly-audit", "trigger_kind": "cron", "enabled": True}
        }
        self.next_schedule_id = 2
        self.work_steps: list[dict[str, object]] = []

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

    async def set_label(self, agent_alias: int, label: str) -> dict[str, object]:
        self.labels[agent_alias] = label
        return {"agent_alias": agent_alias, "label": label}

    async def get_inbox(
        self, agent_alias: int, *, unread_only: bool, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        del agent_alias, unread_only, after_id, limit
        return [{"id": 1, "content": "hi"}]

    async def ack_inbox(self, agent_alias: int, inbox_ids: Sequence[int]) -> int:
        del agent_alias
        return len(inbox_ids)

    async def display_to_user(
        self,
        agent_alias: int,
        content: str,
        *,
        suggestions: Sequence[str] | None = None,
        inbox_id: int | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "id": 77,
            "agent_alias": agent_alias,
            "content": content,
            "suggestions": list(suggestions or ()),
            "inbox_id": inbox_id,
            "operation_key": operation_key,
        }
        targets = [
            SubscriptionTarget(
                str(s["id"]),
                "u-9001",
                ("agent_reply",),
                str(s["delivery_mode"]),
                None if s["webhook_url"] is None else str(s["webhook_url"]),
                None if s["hmac_secret"] is None else str(s["hmac_secret"]),
            )
            for s in self.subs
        ]
        _ = await self.hub.publish("agent_reply", "u-9001", payload, targets)
        return payload

    async def ask(
        self,
        agent_alias: int,
        questions: Sequence[Mapping[str, object]],
        *,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        ids: list[int] = []
        for q in questions:
            qid = self.next_question_id
            self.next_question_id += 1
            self.questions[qid] = {
                "id": qid,
                "agent_alias": agent_alias,
                "status": "open",
                "question": dict(q),
            }
            ids.append(qid)
        return {"agent_alias": agent_alias, "question_ids": ids, "operation_key": operation_key}

    async def close_question(self, agent_alias: int, question_id: int) -> dict[str, object]:
        rec = self.questions.get(question_id)
        if rec is None or rec["agent_alias"] != agent_alias:
            raise LookupError(f"Unknown question {question_id}")
        rec["status"] = "closed"
        return {"agent_alias": agent_alias, "question_id": question_id, "closed": True}

    async def list_open_questions(self, agent_alias: int) -> list[dict[str, object]]:
        return [
            q
            for q in self.questions.values()
            if q["agent_alias"] == agent_alias and q["status"] == "open"
        ]

    async def report_work_steps(
        self,
        agent: int | str | None,
        steps: Sequence[Mapping[str, object]],
        *,
        turn_key: str | None = None,
        inbox_id: int | None = None,
        display_id: int | None = None,
    ) -> dict[str, object]:
        alias = 9001 if agent in (None, "self", 9001, "u-9001") else agent
        resolved_key = turn_key or (
            f"inbox:{inbox_id}" if inbox_id is not None else f"display:{display_id}"
        )
        self.work_steps.append(
            {
                "agent": alias,
                "turn_key": resolved_key,
                "inbox_id": inbox_id,
                "display_id": display_id,
                "steps": [dict(s) for s in steps],
            }
        )
        return {
            "agent_alias": 9001,
            "agent_uuid": "u-9001",
            "turn_key": resolved_key,
            "upserted": len(steps),
            "inbox_id": inbox_id,
            "display_id": display_id,
        }

    async def list_agents(
        self,
        *,
        display_to_user: bool | None = None,
        query: str | None = None,
        kind: str | None = None,
        host: str | None = None,
        harness: str | None = None,
        status: str | None = None,
        before_alias: int | None = None,
        limit: int = 100,
    ) -> dict[str, object]:
        rows: list[dict[str, object]] = [
            {
                "alias": 405,
                "kind": "cluster",
                "host": "mac-mini",
                "harness": "meiva",
                "status": "idling",
                "label": "Lead",
                "display_to_user": True,
            },
            {
                "alias": 9001,
                "kind": "external",
                "host": "mac-mini",
                "harness": "external_mcp",
                "status": "idling",
                "label": self.labels.get(9001, ""),
                "display_to_user": False,
            },
        ]
        exact: dict[str, object | None] = {
            "display_to_user": display_to_user,
            "kind": kind,
            "host": host,
            "harness": harness,
            "status": status,
        }
        filtered = [
            r
            for r in rows
            if _matches_agent_filters(r, exact=exact, before_alias=before_alias, query=query)
        ]
        return {"agents": filtered[:limit], "next_cursor": None, "total": len(filtered)}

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
            "fork_from": params.get("fork_from"),
        }

    async def interrupt_agent(
        self,
        target: int | str,
        *,
        message: str | None = None,
        operation_key: str | None = None,
    ) -> dict[str, object]:
        return {
            "agent": target,
            "interrupted": True,
            "message": message,
            "operation_key": operation_key,
        }

    async def list_machines(self) -> list[dict[str, object]]:
        return [{"name": "mac-mini", "status": "online", "harnesses": ["meiva", "codex"]}]

    async def list_schedules(self) -> list[dict[str, object]]:
        return list(self.schedules.values())

    async def get_schedule(self, schedule_id: int) -> dict[str, object]:
        rec = self.schedules.get(schedule_id)
        if rec is None:
            raise LookupError(f"Unknown schedule {schedule_id}")
        return rec

    async def create_schedule(
        self,
        *,
        name: str,
        trigger_kind: str,
        message: str | None = None,
        script: str | None = None,
        target_agent: int | str | None = None,
        run_at: str | None = None,
        cron_expr: str | None = None,
        interval_seconds: int | None = None,
        timezone: str | None = None,
        timeout_seconds: int = 600,
        description: str | None = None,
        enabled: bool = True,
        machine: str | None = None,
        owner_agent: int | str | None = None,
    ) -> dict[str, object]:
        sid = self.next_schedule_id
        self.next_schedule_id += 1
        rec: dict[str, object] = {
            "id": sid,
            "name": name,
            "trigger_kind": trigger_kind,
            "message": message,
            "script": script,
            "target_agent": target_agent,
            "run_at": run_at,
            "cron_expr": cron_expr,
            "interval_seconds": interval_seconds,
            "timezone": timezone,
            "timeout_seconds": timeout_seconds,
            "description": description,
            "enabled": enabled,
            "machine": machine,
            "owner_agent": owner_agent,
        }
        self.schedules[sid] = rec
        return rec

    async def manage_schedule(self, schedule_id: int, action: str) -> dict[str, object]:
        rec = await self.get_schedule(schedule_id)
        if action == "disable":
            rec["enabled"] = False
        elif action == "enable":
            rec["enabled"] = True
        elif action == "cancel":
            rec["status"] = "cancelled"
        return {"schedule_id": schedule_id, "action": action, "schedule": rec}

    async def memory_search(self, query: str, *, k: int = 5) -> list[dict[str, object]]:
        return [{"path": "rulings/test.md", "score": 0.92, "chunk": f"{query} (top {k})"}]

    async def memory_read(self, path: str) -> dict[str, object]:
        return {"path": path, "content": f"# Note {path}\nhello"}

    async def create_subscription(
        self,
        agent_alias: int,
        event_types: tuple[str, ...],
        delivery_mode: str,
        webhook_url: str | None,
        hmac_secret: str | None,
    ) -> dict[str, object]:
        sub: dict[str, object] = {
            "id": f"sub-{len(self.subs) + 1}",
            "agent_alias": agent_alias,
            "event_types": list(event_types),
            "delivery_mode": delivery_mode,
            "webhook_url": webhook_url,
            "hmac_secret": hmac_secret,
        }
        self.subs.append(sub)
        return sub

    async def list_subscriptions(self, agent_alias: int | None) -> list[dict[str, object]]:
        if agent_alias is None:
            return list(self.subs)
        return [s for s in self.subs if s["agent_alias"] == agent_alias]

    async def delete_subscription(self, subscription_id: str) -> bool:
        before = len(self.subs)
        self.subs = [s for s in self.subs if s["id"] != subscription_id]
        return len(self.subs) < before

    async def poll_events(
        self, agent_alias: int | None, *, after_id: int, limit: int
    ) -> list[dict[str, object]]:
        del agent_alias
        return [e.to_wire() for e in self.hub.poll_since(None, after_id=after_id, limit=limit)]


def make_unit_app(
    *, webhook_transport: httpx.MockTransport | None = None
) -> tuple[FastAPI, list[datetime], MemoryBackend]:
    now_box = [datetime(2026, 12, 15, 12, 0, tzinfo=UTC)]
    secrets_iter = iter(f"fixture-tok-{i:024d}" for i in range(1, 50))
    http_client = (
        None
        if webhook_transport is None
        else httpx.AsyncClient(transport=webhook_transport, timeout=5.0)
    )
    hub = EventHub(clock=lambda: now_box[0], http_client=http_client, allow_loopback_webhooks=True)
    backend = MemoryBackend(hub)
    auth = McpAuthService(
        AuthConfig(TEST_TOKEN_DIGEST, lambda: now_box[0], lambda: next(secrets_iter)),
        MemoryOAuthStore(),
    )
    app = FastAPI()
    app.include_router(
        create_external_mcp_router(
            auth,
            McpService(backend, allow_loopback_webhooks=True, resolve_host=resolve_public),
            hub,
        )
    )
    return app, now_box, backend


async def call_tool(
    client: httpx.AsyncClient,
    rpc_id: int,
    name: str,
    arguments: dict[str, object],
    headers: dict[str, str],
) -> dict[str, object]:
    resp = await client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        headers=headers,
    )
    assert resp.status_code == 200
    return OBJ.validate_python(resp.json()["result"])
