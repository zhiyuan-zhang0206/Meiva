from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.agents.inbox.host_write import InboundRequest, OperationKey, OriginPrincipal
from base.agents.to_user.delivery.sqlite_store import append_inline_publication
from base.api_contracts.agent_contract import Harness
from base.api_contracts.ask import AnswerQuestions, AskBatch
from base.api_contracts.live_chat import (
    AdvanceChatSeen,
    MarkChatUnread,
    SetChatVisibility,
)
from base.api_contracts.notification import NotificationSnapshot, question_tag, unread_tag
from base.api_contracts.self_capability import AskQuery, CloseQuestionQuery, DisplayToUserQuery
from base.cluster.authority.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from base.cluster.authority.tests.hosting_fixture import record_host, record_local
from base.host.boundary.untyped import object_of
from services.agent_runner.agent_host.invocation.external.host_projection_reads import (
    ProjectionReader,
)
from services.agent_runner.agent_host.invocation.host_local import (
    ClientBinding,
    HostLocalNode,
    HostLocalWrites,
    HostScopeCheck,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.callers import (
    ExternalCaller,
)
from services.agent_runner.agent_host.invocation.host_runtime.capabilities.self_capability import (
    SelfAccess,
    SelfCapability,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_publications import (
    AnchoredReply,
    finalize,
    publish_explicit,
)
from services.agent_runner.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from services.agent_runner.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
    merge_snapshots,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.agent_label import (
    display_name,
    write_label,
)
from services.agent_runner.agent_host.invocation.host_runtime.peer.chat_view import write_chat_view
from services.agent_runner.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from services.agent_runner.agent_host.invocation.host_turn_types import (
    HostTurnRecord,
    HostTurnResult,
)
from services.agent_runner.agent_host.invocation.settlement.cli_turns import record_cli_turn
from services.agent_runner.browser_http.app import create_browser_app
from services.agent_runner.browser_http.server import local_route_caller

from ..host_fixture import (
    fixed_now,
    fixed_reply,
)

_USER = OriginPrincipal("user:fixture")
_ORIGIN = "http://127.0.0.1:8280"
_BEARER = "notification-browser-fixture-bearer"


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass(frozen=True, slots=True)
class _AgentSpec:
    born_display: bool = True
    label: str | None = None
    alias: int | None = None


class _World:
    def __init__(self, root: Path, agents: dict[UUID, _AgentSpec]) -> None:
        self.root = root.resolve()
        self.agent_dir = self.root / "agents"
        self.agent_dir.mkdir(parents=True)
        self.active = set(agents)
        node = HostLocalNode(
            self.agent_dir,
            self.root / "host.db",
            CLUSTER,
            frozenset({"mini", "air"}),
            "mini",
            False,
            2,
            Lock(),
        )
        self.writes = HostLocalWrites(
            node, lambda _principal, target: target in self.active, _NoWake()
        )
        self.displays: dict[UUID, bool] = {}
        self.labels: dict[UUID, str | None] = {}
        self.aliases: dict[UUID, int | None] = {}
        for agent, spec in agents.items():
            self._activate(agent, spec)
        self.projection = ProjectionReader(self.writes, now=fixed_now)
        self.notifications = self._notifications(self.projection)

    def _activate(self, agent: UUID, spec: _AgentSpec) -> None:
        (self.agent_dir / str(agent)).mkdir()
        self.writes.activate(agent)
        record_local(self.writes.node.host_db, self.writes.node.local_node, agent)
        self.displays[agent] = spec.born_display
        self.labels[agent] = spec.label
        self.aliases[agent] = spec.alias

    def add_agent(self, agent: UUID, spec: _AgentSpec) -> None:
        self._activate(agent, spec)
        self.active.add(agent)
        self.notifications = self._notifications(self.projection)

    def archive(self, agent: UUID) -> None:
        self.active.remove(agent)
        self.notifications = self._notifications(self.projection)

    def _notifications(self, projection: ProjectionReader) -> HostNotifications:
        return HostNotifications(
            self.writes,
            lambda: tuple(self.active),
            lambda agent: self.displays.get(agent, True),
            self.labels.get,
            self.aliases.get,
            projection,
            snapshot_ttl_s=0.0,
        )


class _NoDelivery:
    def request_cancel(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> HostTurnRecord:
        del agent, inbox_id, authorize
        raise AssertionError("notification routes do not cancel turns")

    async def read_reply(
        self, agent: UUID, inbox_id: int, *, authorize: HostScopeCheck | None = None
    ) -> str | None:
        del agent, inbox_id, authorize
        raise AssertionError("notification routes do not read replies")


def _routes(world: _World, *, notifications: bool = True) -> LocalRoutes:
    return LocalRoutes(
        world.writes,
        _NoDelivery(),
        dict.fromkeys(world.active, Harness.MEIVA),
        _USER,
        projection=world.projection,
        notifications=world.notifications if notifications else None,
    )


def _handlers(world: _World, *, notifications: bool = True):
    return local_user_routes(_routes(world, notifications=notifications), None, None)


async def _snapshot(world: _World) -> NotificationSnapshot:
    status, body, content_type = await _handlers(world)["POST", "/host-local/notifications"](b"{}")
    assert (status, content_type) == (200, "application/json")
    return NotificationSnapshot.model_validate_json(body)


def _publish_inline(world: _World, agent: UUID, content: str, key: str) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = append_inline_publication(conn, key, content, created_at=fixed_now())


def _publish_cli(world: _World, agent: UUID, key: str, text: str) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        assert record_cli_turn(conn, key, fixed_reply(text), now=fixed_now()) is not None


def _chat_view(world: _World, agent: UUID, command: object) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_chat_view(
            conn,
            _USER,
            command,  # pyright: ignore[reportArgumentType]
            born_displayed=world.displays[agent],
        )


def _set_label(world: _World, agent: UUID, text: str) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_label(conn, text)  # pyright: ignore[reportArgumentType]


def _latest_publication_seq(world: _World, agent: UUID) -> int:
    with world.writes.local_turn_transaction(agent, write=False) as (conn, _):
        row = object_of(
            conn.execute(
                "SELECT MAX(seq) FROM agent_timeline_row WHERE publication_id IS NOT NULL"
            ).fetchone
        )
    match row:
        case (int() as value,):
            return value
        case _:
            raise ValueError("Malformed publication sequence")


def _self_capability(world: _World, *, alias_for: Callable[[UUID], int | None]) -> SelfCapability:
    @contextmanager
    def open_inbox(agent: UUID, *, write: bool):
        with world.writes.local_turn_transaction(agent, write=write) as (conn, _):
            yield conn

    class _Inbox:
        def open(self, agent: UUID, *, write: bool):
            return open_inbox(agent, write=write)

    access = SelfAccess(
        writes=world.writes,
        inbox=_Inbox(),  # pyright: ignore[reportArgumentType]
        questions=HostQuestions(world.writes, fixed_now),
        steps=None,
        client_claim=lambda _scope: lambda _conn: None,
    )
    return SelfCapability(
        access,
        alias_for=alias_for,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
        clock=fixed_now,
    )


def _browser_app(world: _World, *, notifications: bool = True):
    handlers = _handlers(world, notifications=notifications)
    return create_browser_app(
        local_route_caller(handlers),
        gateway_token_digest=hashlib.sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 100.0,
        wall_clock=fixed_now().timestamp,
        mint_session=lambda: "s" * 43,
        browser_origins=(_ORIGIN,),
    )


@asynccontextmanager
async def _browser(
    world: _World, *, notifications: bool = True
) -> AsyncGenerator[httpx.AsyncClient, None]:
    app = _browser_app(world, notifications=notifications)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:
        login = await client.post(
            "/api/auth/login",
            headers={
                "X-Meiva-Browser-Origin": _ORIGIN,
                "Origin": _ORIGIN,
                "Authorization": f"Bearer {_BEARER}",
            },
        )
        assert login.status_code == 200
        cookie = login.headers["set-cookie"].split(";", 1)[0]
        client.headers["Cookie"] = cookie
        client.headers["X-Meiva-Browser-Origin"] = _ORIGIN
        yield client


def test_display_name_matches_the_console_and_always_has_a_fallback() -> None:
    assert display_name(AGENT, 7, "Builder") == "#7 · Builder"
    assert display_name(AGENT, 7, None) == "#7"
    assert display_name(AGENT, None, "Builder") == "Builder"
    assert display_name(AGENT, None, None) == str(AGENT)


def test_merge_snapshots_dedups_by_tag_with_local_precedence_and_sorting() -> None:
    def snapshot(agent: UUID, alias: int | None, label: str) -> NotificationSnapshot:
        return NotificationSnapshot.model_validate_json(
            f'{{"notifications":[{{"tag":"{unread_tag(agent)}","kind":"unread",'
            f'"agent":"{agent}","alias":{alias if alias is not None else "null"},'
            f'"subject":"{label}","body":"body"}}]}}'
        )

    local = snapshot(AGENT, 7, "Local")
    remote = NotificationSnapshot.model_validate_json(
        f'{{"notifications":[{{"tag":"{unread_tag(AGENT)}","kind":"unread",'
        f'"agent":"{AGENT}","alias":7,"subject":"Remote","body":"body"}},'
        f'{{"tag":"{unread_tag(OTHER_AGENT)}","kind":"unread",'
        f'"agent":"{OTHER_AGENT}","alias":null,"subject":"#8","body":null}}]}}'
    )
    merged = merge_snapshots(local, (remote,))
    assert [item.tag for item in merged.notifications] == sorted(
        [unread_tag(AGENT), unread_tag(OTHER_AGENT)]
    )
    by_tag = {item.tag: item for item in merged.notifications}
    assert by_tag[unread_tag(AGENT)].subject == "Local"
    assert by_tag[unread_tag(OTHER_AGENT)].subject == "#8"


async def test_host_route_serves_unread_from_a_real_inline_publication_and_advances_seen(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    assert await _snapshot(world) == NotificationSnapshot(notifications=())

    _publish_inline(
        world,
        AGENT,
        "## Done\n\n- **Built** the [report](https://x.test/r)",
        "inline-1",
    )
    snapshot = await _snapshot(world)
    (unread,) = snapshot.notifications
    assert (unread.tag, unread.kind, unread.agent, unread.alias) == (
        unread_tag(AGENT),
        "unread",
        AGENT,
        7,
    )
    assert (unread.subject, unread.body) == ("#7 · Builder", "Done Built the report")

    _publish_inline(world, AGENT, "Newest **output**", "inline-2")
    (replaced,) = (await _snapshot(world)).notifications
    assert replaced.body == "Newest output"

    latest_seq = _latest_publication_seq(world, AGENT)
    _chat_view(
        world,
        AGENT,
        AdvanceChatSeen.model_validate(
            {
                "action": "advance_chat_seen",
                "operation_key": "seen-1",
                "up_to_seq": str(latest_seq),
            }
        ),
    )
    assert await _snapshot(world) == NotificationSnapshot(notifications=())


async def test_manual_unread_alone_creates_and_clears_no_notification(tmp_path: Path) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder")})
    _chat_view(
        world,
        AGENT,
        MarkChatUnread.model_validate({"action": "mark_chat_unread", "operation_key": "manual-1"}),
    )
    assert await _snapshot(world) == NotificationSnapshot(notifications=())

    _publish_inline(world, AGENT, "Real output", "inline-1")
    assert [item.tag for item in (await _snapshot(world)).notifications] == [unread_tag(AGENT)]
    _chat_view(
        world,
        AGENT,
        MarkChatUnread.model_validate({"action": "mark_chat_unread", "operation_key": "manual-2"}),
    )
    assert [item.tag for item in (await _snapshot(world)).notifications] == [unread_tag(AGENT)]
    latest_seq = _latest_publication_seq(world, AGENT)
    _chat_view(
        world,
        AGENT,
        AdvanceChatSeen.model_validate(
            {
                "action": "advance_chat_seen",
                "operation_key": "seen-1",
                "up_to_seq": str(latest_seq),
            }
        ),
    )
    assert await _snapshot(world) == NotificationSnapshot(notifications=())


async def test_questions_open_replay_withdraw_answer_and_close(tmp_path: Path) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    capability = _self_capability(world, alias_for=lambda _agent: 7)
    caller = ExternalCaller(caller=str(AGENT))
    ask = AskQuery.model_validate(
        {
            "caller": str(AGENT),
            "operation_key": "ask-1",
            "questions": [
                {"title": "Deploy now?", "content": "Choose"},
                {"title": "Label release"},
            ],
        }
    )
    asked = await capability.ask(ask, caller)
    replayed = await capability.ask(ask, caller)
    assert replayed.question_ids == asked.question_ids
    snapshot = await _snapshot(world)
    assert [item.tag for item in snapshot.notifications] == sorted(
        question_tag(AGENT, identifier) for identifier in asked.question_ids
    )
    by_tag = {item.tag: item for item in snapshot.notifications}
    first, second = asked.question_ids
    assert by_tag[question_tag(AGENT, first)].subject == "Deploy now?"
    assert by_tag[question_tag(AGENT, first)].body == "#7 · Builder"
    assert by_tag[question_tag(AGENT, second)].subject == "Label release"
    assert all(item.kind == "question" for item in snapshot.notifications)

    _ = await capability.close_question(
        CloseQuestionQuery.model_validate({"caller": str(AGENT), "question_id": first}), caller
    )
    _ = await capability.close_question(
        CloseQuestionQuery.model_validate({"caller": str(AGENT), "question_id": first}), caller
    )
    snapshot = await _snapshot(world)
    assert [item.tag for item in snapshot.notifications] == [question_tag(AGENT, second)]

    questions = HostQuestions(world.writes, fixed_now)
    resolved = questions.answer(
        AGENT,
        AnswerQuestions.model_validate({"expected_ids": [second], "results": [{"id": second}]}),
        OperationKey("answer-1"),
        _USER,
        lambda _state: None,
    )
    assert resolved is not None
    assert await _snapshot(world) == NotificationSnapshot(notifications=())


async def test_eligibility_uses_live_visibility_birth_and_active_sets(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    hidden_user = UUID("0190a000-0000-7000-8000-000000000002")
    born_hidden = UUID("0190a000-0000-7000-8000-000000000003")
    hidden_worker = UUID("0190a000-0000-7000-8000-000000000004")
    new_agent = UUID("0190a000-0000-7000-8000-000000000005")
    world = _World(
        tmp_path,
        {
            AGENT: _AgentSpec(label="Builder", alias=7),
            hidden_user: _AgentSpec(label="Hidden", alias=8),
            born_hidden: _AgentSpec(born_display=False, label="Probe", alias=9),
        },
    )
    world.active.add(hidden_worker)
    world.displays[hidden_worker] = False
    _publish_inline(world, AGENT, "Visible output", "a-1")
    _publish_inline(world, hidden_user, "Hidden output", "b-1")
    _publish_inline(world, born_hidden, "Probe output", "c-1")
    _ = HostQuestions(world.writes, fixed_now).ask(
        born_hidden,
        AskBatch.model_validate(
            {"questions": [{"title": "Hidden question", "question": {"type": "text"}}]}
        ),
        OperationKey("hidden-ask"),
        lambda _conn: None,
    )
    _chat_view(
        world,
        hidden_user,
        SetChatVisibility.model_validate(
            {"action": "set_chat_visibility", "operation_key": "hide-b", "hidden": True}
        ),
    )
    _chat_view(
        world,
        born_hidden,
        SetChatVisibility.model_validate(
            {"action": "set_chat_visibility", "operation_key": "unhide-c", "hidden": False}
        ),
    )
    with caplog.at_level(logging.WARNING):
        snapshot = await _snapshot(world)
    assert [item.tag for item in snapshot.notifications] == [unread_tag(AGENT)]
    assert not any(item.kind == "question" for item in snapshot.notifications)
    assert not any("skipped agent" in message for message in caplog.messages)

    _set_label(world, AGENT, "Renamed")

    _chat_view(
        world,
        hidden_user,
        SetChatVisibility.model_validate(
            {"action": "set_chat_visibility", "operation_key": "unhide-b", "hidden": False}
        ),
    )
    _set_label(world, hidden_user, "Shown")
    snapshot = await _snapshot(world)
    assert {item.tag: item.subject for item in snapshot.notifications} == {
        unread_tag(AGENT): "#7 · Renamed",
        unread_tag(hidden_user): "#8 · Shown",
    }

    world.add_agent(new_agent, _AgentSpec(label="New", alias=10))
    _publish_inline(world, new_agent, "New output", "new-1")
    assert unread_tag(new_agent) in {item.tag for item in (await _snapshot(world)).notifications}
    world.archive(new_agent)
    assert unread_tag(new_agent) not in {
        item.tag for item in (await _snapshot(world)).notifications
    }

    record_host(world.writes.node.host_db, AGENT, "air", local_node="mini")
    with caplog.at_level(logging.WARNING):
        snapshot = await _snapshot(world)
    assert unread_tag(AGENT) not in {item.tag for item in snapshot.notifications}
    assert unread_tag(hidden_user) in {item.tag for item in snapshot.notifications}
    assert any("skipped agent" in message for message in caplog.messages)


async def test_snapshot_merges_remote_snapshots_through_the_peer_hook(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    _publish_inline(world, AGENT, "Local output", "inline-1")
    remote = NotificationSnapshot.model_validate_json(
        json.dumps(
            {
                "notifications": [
                    {
                        "tag": unread_tag(OTHER_AGENT),
                        "kind": "unread",
                        "agent": str(OTHER_AGENT),
                        "alias": 8,
                        "subject": "#8",
                        "body": "Remote output",
                    }
                ]
            }
        )
    )

    async def read_remote() -> tuple[NotificationSnapshot, ...]:
        return (remote,)

    world.notifications = replace(world.notifications, remote_snapshots=read_remote)
    snapshot = await world.notifications.snapshot()
    assert [item.tag for item in snapshot.notifications] == sorted(
        [unread_tag(AGENT), unread_tag(OTHER_AGENT)]
    )


async def test_preview_cache_caches_resolved_text_and_retries_none(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder")})
    calls: list[str] = []
    responses = [
        "fail",
        "Meiva agent to user: **hello** world",
        "Meiva agent to user: second",
    ]

    async def cli_reply(_agent: UUID, result: HostTurnResult) -> str:
        calls.append(result.provider_turn_id)
        value = responses[len(calls) - 1]
        if value == "fail":
            raise ValueError("provisional")
        return value

    world.projection = ProjectionReader(world.writes, cli_reply=cli_reply, now=fixed_now)
    world.notifications = world._notifications(world.projection)
    _publish_cli(world, AGENT, "cli-1", "first")

    (unread,) = (await _snapshot(world)).notifications
    assert unread.body is None and calls == ["first"]
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "hello world" and calls == ["first", "first"]
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "hello world" and calls == ["first", "first"]

    _publish_inline(world, AGENT, "Newer inline **text**", "inline-1")
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "Newer inline text" and len(calls) == 2

    _publish_cli(world, AGENT, "cli-2", "second")
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "second" and calls == ["first", "first", "second"]


async def test_self_display_to_user_and_attached_publications_become_unread(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    capability = _self_capability(world, alias_for=lambda _agent: 7)
    caller = ExternalCaller(caller=str(AGENT))
    published = await capability.display_to_user(
        DisplayToUserQuery.model_validate(
            {"caller": str(AGENT), "content": "Host **message**", "operation_key": "display-1"}
        ),
        caller,
    )
    assert published.content == "Host **message**"
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "Host message"

    receipt = world.writes.accept(
        InboundRequest(
            AGENT,
            _USER,
            OperationKey("chat-for-anchor"),
            "chat",
            "question",
        )
    ).receipt
    binding = ClientBinding(
        binding_id="a" * 32,
        verifier=b"v" * 32,
        cascade_id="fixture-cascade",
        record_path=tmp_path / "transcript.jsonl",
    )
    with world.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute(
            "CREATE TABLE host_client_display_receipt ("
            "operation_key TEXT PRIMARY KEY, digest TEXT NOT NULL, "
            "publication_id INTEGER NOT NULL REFERENCES agent_publications(id)) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE host_client_reply ("
            "reply_key TEXT PRIMARY KEY, "
            "publication_id INTEGER NOT NULL UNIQUE REFERENCES agent_publications(id)) STRICT"
        )
        _ = conn.execute(
            "CREATE TABLE host_client_publication_link ("
            "publication_id INTEGER PRIMARY KEY REFERENCES agent_publications(id), "
            "inbox_id INTEGER NOT NULL REFERENCES host_inbox(id)) STRICT"
        )
        _ = publish_explicit(
            conn,
            binding,
            operation="explicit-1",
            content="Attached **reply**",
            suggestions=(),
            inbox_id=None,
            now=fixed_now(),
        )
        _ = finalize(
            conn,
            AnchoredReply(
                key="anchor-key",
                inbox_id=receipt.inbox_id,
                content=None,
                native_key="n" * 32,
            ),
            fixed_now(),
            key="final-key",
            content="Final **reply**",
        )
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "Final reply"


async def test_browser_route_requires_session_auth_and_returns_the_json_snapshot(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    _publish_inline(world, AGENT, "Browser **output**", "inline-1")
    app = _browser_app(world)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=_ORIGIN
    ) as client:
        assert (await client.get("/api/notifications")).status_code == 401
        login = await client.post(
            "/api/auth/login",
            headers={
                "X-Meiva-Browser-Origin": _ORIGIN,
                "Origin": _ORIGIN,
                "Authorization": f"Bearer {_BEARER}",
            },
        )
        assert login.status_code == 200
        cookie = login.headers["set-cookie"].split(";", 1)[0]
        response = await client.get(
            "/api/notifications",
            headers={"Cookie": cookie, "X-Meiva-Browser-Origin": _ORIGIN},
        )
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["content-type"].startswith("application/json")
        snapshot = NotificationSnapshot.model_validate_json(response.content)
        (unread,) = snapshot.notifications
        assert (unread.tag, unread.subject, unread.body) == (
            unread_tag(AGENT),
            "#7 · Builder",
            "Browser output",
        )
        no_origin = await client.get("/api/notifications", headers={"Cookie": cookie})
        assert no_origin.status_code == 401


async def test_host_route_rejects_malformed_bodies_and_unavailable_host_answers_503(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec()})
    route = _handlers(world)["POST", "/host-local/notifications"]
    for body in (b"", b"not json", b'{"unexpected":true}'):
        status, payload, content_type = await route(body)
        assert (status, content_type) == (400, "application/json")
        assert payload == b'{"error": "invalid request payload"}'
    assert (await route(b" { } "))[0] == 200

    status, payload, content_type = await _handlers(world, notifications=False)[
        "POST", "/host-local/notifications"
    ](b"{}")
    assert (status, content_type) == (503, "application/json")
    assert payload == b'{"error": "notification snapshots are unavailable"}'

    async with _browser(world, notifications=False) as client:
        response = await client.get("/api/notifications")
        assert response.status_code == 503
