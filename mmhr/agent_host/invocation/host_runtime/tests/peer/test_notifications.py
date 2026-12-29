from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest

from base.api_contracts.conversation.chat.live_chat import (
    AdvanceChatSeen,
    ClearChatUnread,
    MarkChatUnread,
    SetChatVisibility,
)
from base.api_contracts.conversation.questions.ask import AnswerQuestions, AskBatch
from base.api_contracts.harness.values import TimelineItem
from base.api_contracts.host.capabilities.agent.self_capability import (
    AskQuery,
    CloseQuestionQuery,
    DisplayToUserQuery,
)
from base.api_contracts.host.transport.external_bridge import (
    BridgeBinding,
    BridgeItemRef,
    BridgeProjection,
)
from base.api_contracts.runtime.agent.agent_contract import Harness
from base.host.boundary.untyped import object_of
from mmhr.agent_host.invocation.external.host_projection_reads import ProjectionReader
from mmhr.agent_host.invocation.host_local import (
    HostLocalNode,
    HostLocalWrites,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.callers import (
    ExternalCaller,
)
from mmhr.agent_host.invocation.host_runtime.capabilities.self_capability import (
    SelfAccess,
    SelfCapability,
)
from mmhr.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import apply_events
from mmhr.agent_host.invocation.host_runtime.interactions.questions import (
    HostQuestions,
)
from mmhr.agent_host.invocation.host_runtime.notifications.snapshot import (
    HostNotifications,
    merge_snapshots,
)
from mmhr.agent_host.invocation.host_runtime.routes import (
    LocalRoutes,
    local_user_routes,
)
from mmhr.agent_host.invocation.host_runtime.user_views.agent_label import (
    write_label,
)
from mmhr.agent_host.invocation.host_runtime.user_views.chat_view import (
    read_chat_view,
    write_chat_view,
)
from mmhr.agent_host.invocation.hosted.rows import Runner
from mmhr.agent_host.invocation.hosted.tests.hosting_fixture import (
    drop_hosted,
    record_hosted,
    set_runner,
)
from mmhr.agent_host.invocation.projected_turn import (
    ProjectedTurn,
    ProjectedTurnResult,
    ProjectedTurnStatus,
    TurnObservation,
)
from mmhr.agent_host.invocation.settlement.delivery_projection import (
    TurnEvidencePlan,
    write_projection,
)
from mmhr.browser_http.app import build_browser_fastapi_app
from mmhr.browser_http.notification_wire import (
    NotificationSnapshot,
    question_tag,
    unread_tag,
)
from mmhr.browser_http.server import local_route_caller
from mmhr.browser_http.tests.door_fakes import signed_in_web
from mmhr.domain.inbox.host_write import OperationKey, OriginPrincipal
from mmhr.domain.peer_contract.tests.ids import (
    AGENT,
    CLUSTER,
    OTHER_AGENT,
)
from mmhr.domain.to_user.delivery.sqlite_store import append_inline_publication

from ..host_fixture import (
    fixed_now,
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
        record_hosted(self.writes.node.host_db, agent)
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
    def running_turn_id(self, agent: UUID) -> str | None:
        return None

    async def queue_compact(self, agent: UUID, operation_key: str) -> None:
        raise AssertionError("notification routes do not queue compaction")

    async def request_cancel(self, agent: UUID, *, turn_id: str) -> bool:
        del agent, turn_id
        raise AssertionError("notification routes do not cancel turns")

    async def read_reply(self, agent: UUID, inbox_id: int) -> str | None:
        del agent, inbox_id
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
        turn = TurnObservation(
            ProjectedTurnResult(
                harness="claude_code",
                session_id="test-session",
                provider_turn_id=text,
            ),
            ProjectedTurnStatus.COMPLETED,
            origin="harness",
        )
        published = write_projection(
            conn,
            turn,
            TurnEvidencePlan((), has_reply=True, reply_mode="prefix"),
            now=fixed_now(),
        )
        assert isinstance(published, ProjectedTurn) and published.reply_item_id is not None


def _chat_view(world: _World, agent: UUID, command: object) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_chat_view(
            conn,
            command,  # pyright: ignore[reportArgumentType]
            born_displayed=world.displays[agent],
        )


def _set_label(world: _World, agent: UUID, text: str) -> None:
    with world.writes.local_turn_transaction(agent, write=True) as (conn, _):
        _ = write_label(conn, text)  # pyright: ignore[reportArgumentType]


def _attention(world: _World, agent: UUID) -> tuple[bool, bool]:
    """The roster's `(unread, has_open_question)` for one Agent."""
    with world.writes.local_turn_transaction(agent, write=False) as (conn, _):
        view = read_chat_view(conn, born_displayed=True)
    return view.unread, view.has_open_question


def _latest_publication_seq(world: _World, agent: UUID) -> int:
    with world.writes.local_turn_transaction(agent, write=False) as (conn, _):
        row = object_of(
            conn.execute(
                "SELECT MAX(seq) FROM timeline_items WHERE kind = 'assistant_message'"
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

    set_runner(world.writes.node.host_db, AGENT, Runner.CLOUD)
    access = SelfAccess(
        writes=world.writes,
        inbox=_Inbox(),  # pyright: ignore[reportArgumentType]
        questions=HostQuestions(world.writes, fixed_now),
        steps=None,
        bridge_inbox=None,
        require_claimed=lambda _agent: None,
    )
    return SelfCapability(
        access,
        alias_for=alias_for,
        allocate_uuid=lambda: UUID("0190a000-0000-7000-8000-000000000999"),
        clock=fixed_now,
    )


def _browser_app(world: _World, *, notifications: bool = True):
    handlers = _handlers(world, notifications=notifications)
    return build_browser_fastapi_app(
        local_route_caller(handlers),
        gateway_token_digest=hashlib.sha256(_BEARER.encode()).hexdigest(),
        monotonic=lambda: 100.0,
        wall_clock=fixed_now().timestamp,
        mint_session=lambda: "s" * 43,
        session_db_path=world.root / "sessions.sqlite3",
        browser_origins=(_ORIGIN,),
        admit=signed_in_web((_ORIGIN,)),
    )


def test_merge_snapshots_dedups_by_tag_whatever_the_order_and_sorts() -> None:
    def snapshot(agent: UUID, alias: int | None, label: str) -> NotificationSnapshot:
        return NotificationSnapshot.model_validate_json(
            f'{{"unavailable_hosts": [], "notifications":[{{"tag":"{unread_tag(agent)}","kind":"unread",'
            f'"agent":"{agent}","alias":{alias if alias is not None else "null"},'
            f'"subject":"{label}","body":"body"}}]}}'
        )

    local = snapshot(AGENT, 7, "Local")
    remote = NotificationSnapshot.model_validate_json(
        f'{{"unavailable_hosts": [], "notifications":[{{"tag":"{unread_tag(AGENT)}","kind":"unread",'
        f'"agent":"{AGENT}","alias":7,"subject":"Remote","body":"body"}},'
        f'{{"tag":"{unread_tag(OTHER_AGENT)}","kind":"unread",'
        f'"agent":"{OTHER_AGENT}","alias":null,"subject":"#8","body":null}}]}}'
    )
    merged = merge_snapshots(local, (remote,))
    assert [item.tag for item in merged.notifications] == sorted(
        [unread_tag(AGENT), unread_tag(OTHER_AGENT)]
    )
    by_tag = {item.tag: item for item in merged.notifications}
    assert merge_snapshots(remote, (local,)) == merged
    assert by_tag[unread_tag(OTHER_AGENT)].subject == "#8"


async def test_host_route_serves_unread_from_a_real_inline_publication_and_advances_seen(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    assert await _snapshot(world) == NotificationSnapshot(unavailable_hosts=(), notifications=())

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
                "up_to_seq": str(latest_seq),
            }
        ),
    )
    assert await _snapshot(world) == NotificationSnapshot(unavailable_hosts=(), notifications=())


async def test_bridge_hidden_reply_does_not_replace_or_create_an_unread_notification(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder")})
    binding = BridgeBinding(
        agent_uuid=AGENT, binding_id="a" * 32, provider="codex", native_session_id="session-1"
    )
    visible = BridgeProjection(
        provider_turn_id="turn-1",
        provider_item_id="visible",
        follows=None,
        item=TimelineItem(
            item_id="visible",
            kind="assistant_message",
            payload="MEIVA_DISPLAY_TO_USER\nBridge answer",
        ),
    )
    hidden = BridgeProjection(
        provider_turn_id="turn-1",
        provider_item_id="hidden",
        follows=BridgeItemRef(provider_turn_id="turn-1", provider_item_id="visible"),
        item=TimelineItem(
            item_id="hidden",
            kind="assistant_message",
            payload="MEIVA_HIDE_FROM_USER\nBridge work log",
        ),
    )
    with world.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, binding, [visible])
    visible_seq = _latest_publication_seq(world, AGENT)
    (notification,) = (await _snapshot(world)).notifications
    assert notification.body == "Bridge answer"

    with world.writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, binding, [hidden])
    assert (await _snapshot(world)).notifications == (notification,)
    projection = ProjectionReader(world.writes)
    assert await projection.read_latest_reply(AGENT) == "Bridge answer"
    assert await projection.read_latest_output(AGENT) == "Bridge work log"

    _chat_view(
        world, AGENT, AdvanceChatSeen(action="advance_chat_seen", up_to_seq=str(visible_seq))
    )
    assert _attention(world, AGENT) == (False, False)
    assert (await _snapshot(world)).notifications == ()


async def test_manual_unread_alone_creates_and_clears_no_notification(tmp_path: Path) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder")})
    _chat_view(
        world,
        AGENT,
        MarkChatUnread.model_validate({"action": "mark_chat_unread"}),
    )
    assert await _snapshot(world) == NotificationSnapshot(unavailable_hosts=(), notifications=())

    _publish_inline(world, AGENT, "Real output", "inline-1")
    assert [item.tag for item in (await _snapshot(world)).notifications] == [unread_tag(AGENT)]
    _chat_view(
        world,
        AGENT,
        MarkChatUnread.model_validate({"action": "mark_chat_unread"}),
    )
    assert [item.tag for item in (await _snapshot(world)).notifications] == [unread_tag(AGENT)]
    latest_seq = _latest_publication_seq(world, AGENT)
    _chat_view(
        world,
        AGENT,
        AdvanceChatSeen.model_validate(
            {
                "action": "advance_chat_seen",
                "up_to_seq": str(latest_seq),
            }
        ),
    )
    assert await _snapshot(world) == NotificationSnapshot(unavailable_hosts=(), notifications=())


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
    )
    assert resolved is not None
    assert await _snapshot(world) == NotificationSnapshot(unavailable_hosts=(), notifications=())


def test_an_open_question_outlasts_reading_until_answered_or_closed(tmp_path: Path) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec(label="Builder", alias=7)})
    questions = HostQuestions(world.writes, fixed_now)
    asked = questions.ask(
        AGENT,
        AskBatch.model_validate(
            {
                "questions": [
                    {"title": title, "question": {"type": "text"}}
                    for title in ("Deploy now?", "Label release")
                ]
            }
        ),
        OperationKey("ask-1"),
        lambda _conn: None,
    )
    first, second = asked.ids
    assert _attention(world, AGENT) == (False, True)

    # Reading ends a manual mark, not the question.
    _chat_view(world, AGENT, MarkChatUnread(action="mark_chat_unread"))
    _chat_view(world, AGENT, ClearChatUnread(action="clear_chat_unread", observed_revision="1"))
    assert _attention(world, AGENT) == (False, True)

    questions.close(AGENT, first, lambda _conn: None)
    assert _attention(world, AGENT) == (False, True)

    _ = questions.answer(
        AGENT,
        AnswerQuestions.model_validate({"expected_ids": [second], "results": [{"id": second}]}),
        OperationKey("answer-1"),
        _USER,
    )
    assert _attention(world, AGENT) == (False, False)


async def test_hiding_leaves_an_open_question_open_until_a_new_one_shows_the_agent(
    tmp_path: Path,
) -> None:
    world = _World(tmp_path, {AGENT: _AgentSpec()})
    questions = HostQuestions(world.writes, fixed_now)

    def ask(title: str, key: str) -> int:
        body = AskBatch.model_validate(
            {"questions": [{"title": title, "question": {"type": "text"}}]}
        )
        return questions.ask(AGENT, body, OperationKey(key), lambda _conn: None).ids[0]

    def hidden() -> bool:
        with world.writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            return read_chat_view(conn, born_displayed=True).hidden

    first = ask("Deploy now?", "ask-1")
    _publish_inline(world, AGENT, "waiting for you", "reply-1")

    _chat_view(world, AGENT, SetChatVisibility(action="set_chat_visibility", hidden=True))
    assert (hidden(), _attention(world, AGENT)) == (True, (False, True))
    assert [question.id for question in questions.read(AGENT)] == [first]
    assert (await _snapshot(world)).notifications == ()
    # The asker repeating its call is not a new question.
    assert ask("Deploy now?", "ask-1") == first
    assert hidden() is True

    second = ask("Label release", "ask-2")
    assert hidden() is False
    assert [item.tag for item in (await _snapshot(world)).notifications] == sorted(
        question_tag(AGENT, identifier) for identifier in (first, second)
    )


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
    (probe_question,) = (
        HostQuestions(world.writes, fixed_now)
        .ask(
            born_hidden,
            AskBatch.model_validate(
                {"questions": [{"title": "Hidden question", "question": {"type": "text"}}]}
            ),
            OperationKey("hidden-ask"),
            lambda _conn: None,
        )
        .ids
    )
    _chat_view(
        world,
        hidden_user,
        SetChatVisibility.model_validate({"action": "set_chat_visibility", "hidden": True}),
    )
    with caplog.at_level(logging.WARNING):
        snapshot = await _snapshot(world)
    # Born hidden, then given something for the user: it notifies like any other shown Agent.
    assert {item.tag for item in snapshot.notifications} == {
        unread_tag(AGENT),
        unread_tag(born_hidden),
        question_tag(born_hidden, probe_question),
    }
    assert not any("skipped agent" in message for message in caplog.messages)

    HostQuestions(world.writes, fixed_now).close(born_hidden, probe_question, lambda _conn: None)
    _chat_view(
        world,
        born_hidden,
        SetChatVisibility.model_validate({"action": "set_chat_visibility", "hidden": True}),
    )

    _set_label(world, AGENT, "Renamed")

    _chat_view(
        world,
        hidden_user,
        SetChatVisibility.model_validate({"action": "set_chat_visibility", "hidden": False}),
    )
    _set_label(world, hidden_user, "Shown")
    # Hiding marked it read: showing it again brings nothing back until it says something new.
    assert [item.tag for item in (await _snapshot(world)).notifications] == [unread_tag(AGENT)]
    _publish_inline(world, hidden_user, "More output", "b-2")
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

    drop_hosted(world.writes.node.host_db, AGENT)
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
                "unavailable_hosts": [],
                "notifications": [
                    {
                        "tag": unread_tag(OTHER_AGENT),
                        "kind": "unread",
                        "agent": str(OTHER_AGENT),
                        "alias": 8,
                        "subject": "#8",
                        "body": "Remote output",
                    }
                ],
            }
        )
    )

    async def read_remote() -> tuple[tuple[NotificationSnapshot, ...], tuple[str, ...]]:
        return (remote,), ()

    world.notifications = replace(world.notifications, remote_snapshots=read_remote)
    snapshot = await world.notifications.snapshot()
    assert [item.tag for item in snapshot.notifications] == sorted(
        [unread_tag(AGENT), unread_tag(OTHER_AGENT)]
    )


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

    _ = await capability.display_to_user(
        DisplayToUserQuery(
            caller=str(AGENT), content="Attached **reply**", operation_key="explicit-1"
        ),
        ExternalCaller(str(AGENT), local=True),
    )
    (unread,) = (await _snapshot(world)).notifications
    assert unread.body == "Attached reply"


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
