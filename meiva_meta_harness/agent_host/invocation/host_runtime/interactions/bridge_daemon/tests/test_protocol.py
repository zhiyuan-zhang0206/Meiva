"""Exercise the daemon routes, Host ledger and SQL replay boundary together."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind, TimelineItemStatus
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_BINDINGS,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeBindings,
    BridgeHint,
    BridgePage,
    BridgePayload,
    BridgeProjection,
    BridgeStatus,
)
from base.api_contracts.harness.values import TimelineItem
from base.host.boundary.untyped import object_of
from base.lm.harness.claude.delivery import key_uuid
from base.lm.harness.session import BackgroundItem, BackgroundKind
from base.lm.pricing.archive import load_price_book
from base.log import logger
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    apply_events,
    read_bridge_background,
    read_projected_status,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.tests.record_order_fixture import (
    in_order,
)
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.inbox.quiet_notice import QUIET_NOTICE_PAYLOAD
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_AUTH = {"Authorization": "Bearer machine-token"}


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class _Grant:
    loop: asyncio.AbstractEventLoop
    checked: asyncio.Event = field(default_factory=asyncio.Event)
    calls: int = 0
    revoked: bool = False

    def authenticate(self, token: str) -> None:
        if f"Bearer {token}" != _AUTH["Authorization"]:
            raise BridgeRequestError(401, "unauthorized", "Invalid local Meiva token")

    def authorize(self, binding: BridgeBinding) -> None:
        if (
            self.revoked
            or binding.agent_uuid != _SCOPE.agent_uuid
            or binding.binding_id != _SCOPE.binding_id
            or binding.provider != _SCOPE.provider
            or binding.native_session_id != _SCOPE.native_session_id
        ):
            raise BridgeRequestError(403, "binding_forbidden", "Binding not authorized")
        self.calls += 1
        if self.calls == 2:
            _ = self.loop.call_soon_threadsafe(self.checked.set)


def _fixture(path: Path) -> tuple[httpx.AsyncClient, HostLocalWrites, EventHub, _Grant]:
    node = HostLocalNode(
        path, path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    grant = _Grant(asyncio.get_running_loop())
    hub = EventHub(clock=lambda: datetime(2026, 12, 20, tzinfo=UTC))
    app = FastAPI()
    app.include_router(
        create_bridge_router(
            HostBridgeProtocol(
                writes,
                grant.authenticate,
                grant.authorize,
                lambda: [_SCOPE],
                RecordedCallBooks(writes, load_price_book()),
                lambda: datetime(2026, 12, 20, tzinfo=UTC),
            ),
            hub,
        )
    )
    return (
        httpx.AsyncClient(
            base_url="http://host", transport=httpx.ASGITransport(app=app), headers=_AUTH
        ),
        writes,
        hub,
        grant,
    )


def _accept(
    writes: HostLocalWrites,
    key: str,
    mode: InboxDelivery = InboxDelivery.STEER,
    *,
    content: str | None = None,
    origin: str = "user",
) -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(origin),
            OperationKey(key),
            InboxKind.PEER if origin.startswith("agent:") else InboxKind.USER,
            key if content is None else content,
            delivery=mode,
        )
    ).receipt.inbox_id


async def _post(client: httpx.AsyncClient, path: str, body: Mapping[str, object]) -> httpx.Response:
    return await client.post(path, json={**_SCOPE.model_dump(mode="json"), **body})


async def _page(client: httpx.AsyncClient, *, cursor: int = 0, limit: int = 100) -> BridgePage:
    reply = await _post(client, BRIDGE_PULL, {"cursor": cursor, "limit": limit})
    _ = reply.raise_for_status()
    return BridgePage.model_validate_json(reply.content)


async def _events(client: httpx.AsyncClient, *payloads: BridgePayload) -> httpx.Response:
    return await _post(
        client,
        BRIDGE_EVENTS,
        {"record_home": "/fixture-home", "events": [p.model_dump(mode="json") for p in payloads]},
    )


def _operation_id(writes: HostLocalWrites, inbox_id: int) -> str:
    """The id that the Bridge sends the message under, and the CLI records."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        match object_of(
            conn.execute(
                "SELECT inbox_operation_id FROM host_inbox WHERE id = ?", (inbox_id,)
            ).fetchone
        ):
            case (str(operation_id),):
                return operation_id
            case other:
                raise AssertionError(f"expected one str inbox_operation_id, got {other!r}")


@pytest.mark.parametrize(
    "override, status",
    [
        ({"cursor": "1"}, 400),
        ({"extra": True}, 400),
        ({"agent_uuid": "00000000-0000-7000-a000-00000000f022"}, 403),
        ({"native_session_id": "other"}, 403),
    ],
)
async def test_pull_enforces_schema_and_binding(
    tmp_path: Path, override: dict[str, object], status: int
) -> None:
    client, *_ = _fixture(tmp_path)
    async with client:
        assert (await _post(client, BRIDGE_PULL, override)).status_code == status


async def test_every_route_requires_the_machine_token(tmp_path: Path) -> None:
    client, *_ = _fixture(tmp_path)
    scope = _SCOPE.model_dump(mode="json")
    wrong = {"Authorization": "Bearer model"}
    async with client:
        twice = [*_AUTH.items(), ("Authorization", "Bearer second")]
        assert (await client.post(BRIDGE_PULL, json=scope, headers=twice)).status_code == 400
        for path, headers in ((BRIDGE_ACK, {"Authorization": ""}), (BRIDGE_PULL, wrong)):
            assert (await client.post(path, json=scope, headers=headers)).status_code == 401
        assert (await client.get(BRIDGE_BINDINGS, headers=wrong)).status_code == 401
        feed = await client.get(BRIDGE_BINDINGS)
        assert BridgeBindings.model_validate_json(feed.content).bindings == [_SCOPE]
        bad = await client.get(BRIDGE_HINTS, params={**scope, "unexpected": "bad"})
        assert bad.status_code == 400


async def test_a_retired_message_type_is_never_offered(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    retired, kept = _accept(writes, "old"), _accept(writes, "new")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("UPDATE host_inbox SET kind = 'retired' WHERE id = ?", (retired,))
    async with client:
        assert [item.inbox_id for item in (await _page(client)).items] == [kept]


async def test_an_idle_bridge_is_not_woken_by_a_quiet_notice_alone(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    quiet = _quiet_notice(writes, "quiet-one")
    async with client:
        assert (await _events(client, BridgeStatus(status="idle"))).status_code == 204
        assert (await _page(client)).items == []

        message = _accept(writes, "hello")
        page = await _page(client)
        assert [item.inbox_id for item in page.items] == [quiet, message]

        # A running session takes a quiet notice like any steer input.
        assert (await _events(client, BridgeStatus(status="running"))).status_code == 204
        second = _quiet_notice(writes, "quiet-two")
        page = await _page(client)
        assert [item.inbox_id for item in page.items] == [quiet, message, second]


def _quiet_notice(writes: HostLocalWrites, key: str) -> int:
    return writes.store_notice(
        InboundRequest(
            AGENT,
            OriginPrincipal("system"),
            OperationKey(key),
            InboxKind.SYSTEM_NOTICE,
            f"quiet notice {key}",
            payload_json=QUIET_NOTICE_PAYLOAD,
        )
    ).receipt.inbox_id


async def test_pull_rescans_pending_and_ack_commits_receipt_atomically(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    ids = [_accept(writes, key) for key in ("first", "second", "third")]
    async with client:
        gap = await _post(client, BRIDGE_PULL, {"cursor": ids[-1] + 1})
        assert (gap.status_code, gap.json()["code"], gap.json()["watermark"]) == (
            409,
            "cursor_gap",
            ids[-1],
        )
        first_page = await _page(client, limit=2)
        assert [item.inbox_id for item in first_page.items] == ids[:2]
        assert first_page.next_cursor == ids[1]
        assert [item.inbox_id for item in (await _page(client, cursor=ids[1])).items] == ids[2:]
        first, second = first_page.items
        ack = first.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        receipt = {"provider": "antigravity", "native_key": "native-first"}
        ack["receipt"] = receipt
        assert (
            await _post(client, BRIDGE_ACK, {**ack, "operation_id": "other"})
        ).status_code == 409
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": False}
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": True}
        assert (
            await _post(
                client, BRIDGE_ACK, {**ack, "receipt": {**receipt, "native_key": "changed"}}
            )
        ).status_code == 409
        other = {
            **second.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json"),
            "receipt": receipt,
        }
        assert (await _post(client, BRIDGE_ACK, other)).status_code == 409
        assert [item.inbox_id for item in (await _page(client)).items] == ids[1:]


async def test_running_bridge_holds_queue_after_steer_until_idle(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        assert (await _events(client, BridgeStatus(status="running"))).status_code == 204
        before = _accept(writes, "queued-before", InboxDelivery.QUEUE)
        assert (await _page(client)).items == []
        steer = _accept(writes, "steering")
        after = _accept(writes, "queued-after", InboxDelivery.QUEUE)
        page = await _page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in page.items] == [
            (before, InboxDelivery.QUEUE),
            (steer, InboxDelivery.STEER),
        ]
        assert (await _events(client, BridgeStatus(status="idle"))).status_code == 204
        assert [item.inbox_id for item in (await _page(client)).items] == [before, steer, after]


async def test_events_reject_unknown_fields(tmp_path: Path) -> None:
    client, *_ = _fixture(tmp_path)
    invalid = {
        "kind": "projection",
        "provider_turn_id": "turn",
        "provider_item_id": "item",
        "item": {"item_id": "item", "kind": "agent_chat", "payload": "reply", "extra": 1},
    }
    async with client:
        assert (
            await _post(
                client, BRIDGE_EVENTS, {"record_home": "/fixture-home", "events": [invalid]}
            )
        ).status_code == 400


async def test_a_record_item_read_under_another_turn_stays_one_row(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    item = TimelineItem(item_id="h7.0.0", kind="assistant_message", payload="reply")
    async with client:
        for turn in ("turn-1", "turn-2"):
            reading = BridgeProjection(
                provider_turn_id=turn, provider_item_id="h7.0.0", follows=None, item=item
            )
            assert (await _events(client, reading)).status_code == 204
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_of(conn.execute("SELECT item_id, turn_id FROM timeline_items").fetchall)
    assert rows == [(f"br:{_SCOPE.binding_id}:h7.0.0", f"br:{_SCOPE.binding_id}:turn-2")]


async def test_a_joined_record_row_without_an_input_id_stays_joined(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    inbox_id = _accept(writes, "sent")
    item = TimelineItem(item_id="h9.0.0", kind="user_message", payload="sent")
    async with client:
        recorded = BridgeProjection(
            provider_turn_id="turn-1",
            provider_item_id="h9.0.0",
            follows=None,
            input_key=_operation_id(writes, inbox_id),
            item=item,
        )
        assert (await _events(client, recorded)).status_code == 204
        again = recorded.model_copy(update={"input_key": None})
        assert (await _events(client, again)).status_code == 204
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = object_of(conn.execute("SELECT item_id FROM timeline_items").fetchall)
    assert rows == [(f"inbox:{inbox_id}",)]


async def test_an_item_that_does_not_say_what_it_follows_is_refused(tmp_path: Path) -> None:
    """A Bridge of an older release sends it again once it is restarted on the new one."""
    client, writes, _hub, _grant = _fixture(tmp_path)
    item = _assistant_projection("turn-1", "item-1", "a reply").model_dump(mode="json")
    del item["follows"]
    async with client:
        batch = {"record_home": "/fixture-home", "events": [item]}
        assert (await _post(client, BRIDGE_EVENTS, batch)).status_code == 400
    assert _timeline_order(writes) == []


async def test_an_item_the_timeline_refuses_is_accepted_and_logged_without_its_content(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    lines: list[str] = []
    sink = logger.add(lines.append, level="ERROR", diagnose=False)

    def projection(kind: TimelineItemKind, text: str) -> BridgeProjection:
        item = TimelineItem(item_id="item-1", kind=kind.value, payload=text)
        return BridgeProjection(
            provider_turn_id="turn-1", provider_item_id="item-1", follows=None, item=item
        )

    try:
        async with client:
            first = projection(TimelineItemKind.ASSISTANT_MESSAGE, "private one")
            assert (await _events(client, first)).status_code == 204
            changed = projection(TimelineItemKind.REASONING, "private two")
            following = _assistant_projection("turn-1", "item-2", "the next one")
            read = in_order([following], after=first)
            assert (await _events(client, changed, *read)).status_code == 204
    finally:
        logger.remove(sink)
    assert [kind for _, kind in _timeline_order(writes)] == [
        "assistant_message",
        "system_note",
        "assistant_message",
    ]
    logged = "".join(lines)
    assert "item kind=reasoning turn=turn-1 item=item-1" in logged
    assert "ItemConflictError" in logged
    assert "private" not in logged


async def test_stream_reports_the_inbox_watermark_and_stops_after_revoke(tmp_path: Path) -> None:
    client, writes, hub, grant = _fixture(tmp_path)
    inbox_id = _accept(writes, "pending-before-reconnect")
    query = {
        "agent_uuid": str(_SCOPE.agent_uuid),
        "binding_id": _SCOPE.binding_id,
        "provider": _SCOPE.provider,
        "native_session_id": _SCOPE.native_session_id,
    }
    async with client, asyncio.timeout(5):
        stream = asyncio.create_task(client.get(BRIDGE_HINTS, params=query))
        _ = await grant.checked.wait()
        grant.revoked = True
        hub.nudge(bridge_hint_key(AGENT))
        response = await stream
        assert response.status_code == 200
        [data] = [line.removeprefix("data: ") for line in response.text.splitlines() if line]
        hint = BridgeHint.model_validate_json(data)
        assert hint.inbox_watermark == inbox_id
        for path in (BRIDGE_PULL, BRIDGE_ACK, BRIDGE_EVENTS):
            match path:
                case "/bridge/v1/inbox/pull":
                    payload: dict[str, object] = {}
                case "/bridge/v1/inbox/ack":
                    payload = {
                        "inbox_id": inbox_id,
                        "operation_id": "pending",
                        "receipt": {"provider": "antigravity", "native_key": "pending"},
                    }
                case _:
                    payload = {
                        "record_home": "/fixture-home",
                        "events": [BridgeStatus(status="idle").model_dump(mode="json")],
                    }
            assert (await _post(client, path, payload)).status_code == 403


def _running_background_status() -> BridgeStatus:
    return BridgeStatus(
        status="running",
        background_items=[
            BridgeBackgroundItem(
                kind="agent",
                description="Researcher (sub-1)",
                item_id="sub-1",
                working=True,
            ),
            BridgeBackgroundItem(
                kind="command",
                description="[daemon] http.server",
                item_id="cascade/task-8186",
            ),
            BridgeBackgroundItem(
                kind="schedule",
                description="cron tick",
                item_id="cascade/task-10",
                until=200.0,
            ),
        ],
    )


def _pending(writes: HostLocalWrites, *, now: float) -> tuple[BackgroundItem, ...]:
    with writes.read_agent(AGENT) as conn:
        items = read_bridge_background(conn, _SCOPE.binding_id)
    return tuple(item for item in items if item.pending_at(now))


async def test_bridge_status_updates_and_expires_stored_background(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    running = _running_background_status()
    async with client:
        assert (await _events(client, running)).status_code == 204
        active = _pending(writes, now=100.0)
        assert [(item.kind, item.item_id) for item in active] == [
            (BackgroundKind.AGENT, "sub-1"),
            (BackgroundKind.COMMAND, "cascade/task-8186"),
            (BackgroundKind.SCHEDULE, "cascade/task-10"),
        ]
        assert [item.item_id for item in _pending(writes, now=200.0)] == [
            "sub-1",
            "cascade/task-8186",
        ]
        assert (
            await _events(client, BridgeStatus(status="idle", background_items=[]))
        ).status_code == 204
        assert _pending(writes, now=100.0) == ()


async def test_bridge_status_working_false_allows_queue_and_preserves_liveness_axes(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        event = BridgeStatus(
            status="running",
            working=False,
            background_items=[
                BridgeBackgroundItem(
                    kind="agent",
                    description="idle schedule child",
                    item_id="sub-1",
                    working=False,
                ),
                BridgeBackgroundItem(
                    kind="command",
                    description="server daemon",
                    item_id="cmd-1",
                    parent_id="sub-1",
                ),
            ],
        )
        assert (await _events(client, event)).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id) == "idle"
        queued = _accept(writes, "queued-while-active", InboxDelivery.QUEUE)
        page = await _page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in page.items] == [
            (queued, InboxDelivery.QUEUE)
        ]
        pending = _pending(writes, now=100.0)
        assert [(item.item_id, item.working, item.parent_id) for item in pending] == [
            ("sub-1", False, None),
            ("cmd-1", False, "sub-1"),
        ]
        assert (await _events(client, BridgeStatus(status="idle", working=True))).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id) == "running"
        _ = _accept(writes, "steering-while-working", InboxDelivery.STEER)
        blocked = _accept(writes, "queued-while-working", InboxDelivery.QUEUE)
        pulled = [item.inbox_id for item in (await _page(client)).items]
        assert blocked not in pulled
        assert (
            await _events(client, BridgeStatus(status="unavailable", working=False))
        ).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id) == "unavailable"
        assert _pending(writes, now=100.0) == ()


def _user_projection(
    text: str,
    *,
    turn_id: str,
    item_id: str,
    source: str | None = "unmatched",
    images: list[str] | None = None,
    input_key: str | None = None,
) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        input_key=input_key,
        item=TimelineItem(
            item_id=item_id,
            kind="user_message",
            source=source,
            payload=text,
            images=images,
        ),
    )


def _work_projection(turn_id: str, item_id: str, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        item=TimelineItem(item_id=item_id, kind="reasoning", payload=text),
    )


async def _ack_all(client: httpx.AsyncClient) -> list[int]:
    page = await _page(client)
    acked: list[int] = []
    for item in page.items:
        ack = item.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": item.operation_id}
        reply = await _post(client, BRIDGE_ACK, ack)
        _ = reply.raise_for_status()
        acked.append(item.inbox_id)
    return acked


def _user_items(writes: HostLocalWrites) -> list[tuple[str, str, str | None, str | None]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        page = TimelineStoreV4().read_page(conn, limit=50)
    return [
        (item.item_id, item.payload, item.source, item.meta.provider_turn_id)
        for item in page.items
        if item.kind is TimelineItemKind.USER_MESSAGE
    ]


async def _post_events_ok(client: httpx.AsyncClient, *events: BridgePayload) -> None:
    reply = await _events(client, *events)
    _ = reply.raise_for_status()


def _timeline_order(writes: HostLocalWrites) -> list[tuple[str, str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        page = TimelineStoreV4().read_page(conn, limit=50)
    return [(item.item_id, item.kind.value) for item in page.items]


def _assistant_projection(turn_id: str, item_id: str, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        follows=None,
        item=TimelineItem(item_id=item_id, kind="assistant_message", payload=text),
    )


async def test_mid_turn_ui_message_does_not_duplicate_after_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        prompt = _user_projection("first prompt", turn_id="main:agy:10", item_id="h10.0.0")
        step = _work_projection("main:agy:10", "h11.0.0", "step1")
        await _post_events_ok(client, BridgeStatus(status="running"), *in_order([prompt, step]))
        inbox_id = _accept(writes, "op-mid", content="dispatch a worker")
        assert await _ack_all(client) == [inbox_id]
        # ACK alone does not mark the inbox completed before the provider emits USER_INPUT.
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            acked_item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert acked_item is not None
            assert acked_item.status is TimelineItemStatus.PENDING
        # Turn 1 finishes (Worked + Assistant) before Antigravity emits USER_INPUT for User 2.
        user_proj = _user_projection(
            "dispatch a worker",
            turn_id="main:agy:20",
            item_id="h20.0.0",
            input_key=_operation_id(writes, inbox_id),
        )
        record = [
            _work_projection("main:agy:10", "h12.0.0", "step2"),
            _assistant_projection("main:agy:10", "h13.0.0", "turn 1 reply"),
            user_proj,
            _work_projection("main:agy:20", "h21.0.0", "step3"),
        ]
        await _post_events_ok(client, *in_order(record, after=step))
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            promoted = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert promoted is not None
            promoted_seq, promoted_rev = promoted.seq, promoted.rev
            assert promoted.status is TimelineItemStatus.COMPLETED
        # The same record row sent again neither duplicates nor promotes.
        await _post_events_ok(client, user_proj)
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            after_replay = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert after_replay is not None
            assert (after_replay.seq, after_replay.rev) == (promoted_seq, promoted_rev)
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":h10.0.0", "first prompt", "unmatched", "main:agy:10"),
            (f"inbox:{inbox_id}", "dispatch a worker", "user", "main:agy:20"),
        ]
        br_prefix = "br:" + "a" * 32
        assert _timeline_order(writes)[:6] == [
            (f"{br_prefix}:h10.0.0", "user_message"),
            (f"{br_prefix}:h11.0.0", "reasoning"),
            (f"{br_prefix}:h12.0.0", "reasoning"),
            (f"{br_prefix}:h13.0.0", "assistant_message"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:h21.0.0", "reasoning"),
        ]


async def test_mid_turn_steer_promotes_between_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        prompt = _user_projection("first", turn_id="main:agy:1", item_id="h1.0.0")
        step = _work_projection("main:agy:1", "h2.0.0", "worked 1")
        await _post_events_ok(client, BridgeStatus(status="running"), *in_order([prompt, step]))
        inbox_id = _accept(writes, "op-steer", content="steer now")
        assert await _ack_all(client) == [inbox_id]
        # Worked 1b arrives before provider injects the steer; Worked 2 + Assistant 1 follow it.
        record = [
            _work_projection("main:agy:1", "h3.0.0", "worked 1b"),
            _user_projection(
                "steer now",
                turn_id="main:agy:1",
                item_id="h4.0.0",
                input_key=_operation_id(writes, inbox_id),
            ),
            _work_projection("main:agy:1", "h5.0.0", "worked 2"),
            _assistant_projection("main:agy:1", "h6.0.0", "done"),
        ]
        await _post_events_ok(client, *in_order(record, after=step))
        br_prefix = "br:" + "a" * 32
        assert _timeline_order(writes) == [
            (f"{br_prefix}:h1.0.0", "user_message"),
            (f"{br_prefix}:h2.0.0", "reasoning"),
            (f"{br_prefix}:h3.0.0", "reasoning"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:h5.0.0", "reasoning"),
            (f"{br_prefix}:h6.0.0", "assistant_message"),
        ]


async def test_consecutive_mid_turn_messages_and_identical_text_preserve_all_inputs(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        assert (await _events(client, BridgeStatus(status="running"))).status_code == 204
        first = _accept(writes, "op-1", content="steer one")
        second = _accept(writes, "op-2", content="steer two")
        dup_a = _accept(writes, "op-dup-a", content="ok")
        dup_b = _accept(writes, "op-dup-b", content="ok")
        assert await _ack_all(client) == [first, second, dup_a, dup_b]

        events = [
            _work_projection("main:agy:1", "h2.0.0", "still working"),
            *(
                _user_projection(
                    text,
                    turn_id=f"main:agy:{turn}0",
                    item_id=f"h{turn}0.0.0",
                    input_key=_operation_id(writes, inbox_id),
                )
                for turn, (inbox_id, text) in enumerate(
                    [(first, "steer one"), (second, "steer two"), (dup_a, "ok"), (dup_b, "ok")], 1
                )
            ),
        ]
        assert (await _events(client, *events)).status_code == 204
        assert _user_items(writes) == [
            (f"inbox:{first}", "steer one", "user", "main:agy:10"),
            (f"inbox:{second}", "steer two", "user", "main:agy:20"),
            (f"inbox:{dup_a}", "ok", "user", "main:agy:30"),
            (f"inbox:{dup_b}", "ok", "user", "main:agy:40"),
        ]


async def test_only_the_recorded_input_id_joins_an_inbox_row(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        inbox_id = _accept(writes, "op-same", content="same text")
        typed = _user_projection("same text", turn_id="t1", item_id="i1")
        foreign = _user_projection("same text", turn_id="t2", item_id="i2", input_key="not-ours")
        delivered = _user_projection(
            "what the record shows",
            turn_id="t3",
            item_id="i3",
            input_key=_operation_id(writes, inbox_id),
        )
        assert (await _events(client, typed, foreign)).status_code == 204
        assert (await _events(client, delivered)).status_code == 204
        prefix = "br:" + "a" * 32
        assert _user_items(writes) == [
            (f"{prefix}:i1", "same text", "unmatched", "t1"),
            (f"{prefix}:i2", "same text", "unmatched", "t2"),
            (f"inbox:{inbox_id}", "same text", "user", "t3"),
        ]


async def test_claude_code_records_the_uuid_derived_from_the_input_id(tmp_path: Path) -> None:
    node = HostLocalNode(
        tmp_path, tmp_path / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (tmp_path / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT)
    inbox_id = _accept(writes, "op-claude", content="hello")
    scope = _SCOPE.model_copy(update={"provider": "claude_code"})
    recorded = _user_projection(
        "hello",
        turn_id="t1",
        item_id="i1",
        input_key=key_uuid(_operation_id(writes, inbox_id)),
    )
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_events(conn, scope, [recorded])
    assert _user_items(writes) == [(f"inbox:{inbox_id}", "hello", "user", "t1")]


async def test_a_recorded_input_is_delivered_and_its_late_ack_matches(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        inbox_id = _accept(writes, "op-race", content="hello race\n")
        (offered,) = (await _page(client)).items
        # The record shows the message before POST /bridge/v1/inbox/ack arrives.
        recorded = _user_projection(
            "hello race", turn_id="main:agy:9", item_id="h9.0.0", input_key=offered.operation_id
        )
        assert (await _events(client, recorded)).status_code == 204
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert item is not None
            assert item.status is TimelineItemStatus.COMPLETED
        page = await _page(client)
        assert (page.items, page.read_from_turn_id) == ([], "main:agy:9")
        ack = offered.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": offered.operation_id}
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": True}
        assert _user_items(writes) == [(f"inbox:{inbox_id}", "hello race\n", "user", "main:agy:9")]


async def test_a_pull_names_the_first_turn_the_host_holds(tmp_path: Path) -> None:
    client, _writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        assert (await _page(client)).read_from_turn_id is None
        await _post_events_ok(
            client,
            _assistant_projection("t1", "i1", "one"),
            _assistant_projection("t2", "i2", "two"),
        )
        assert (await _page(client)).read_from_turn_id == "t1"


async def test_updating_existing_projected_user_item_does_not_steal_later_inbox_row(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        # First a native message "ping" is inserted at br:...:i1.
        initial = _user_projection("ping", turn_id="t1", item_id="i1")
        assert (await _events(client, initial)).status_code == 204
        # Later the user sends "ping" via Meiva UI.
        inbox_id = _accept(writes, "op-ping", content="ping")
        assert await _ack_all(client) == [inbox_id]
        # Re-emitting an update for the existing native item_id must update i1, not inbox:<id>.
        updated = _user_projection(
            "ping",
            turn_id="t1",
            item_id="i1",
            source="bridge",
            input_key=_operation_id(writes, inbox_id),
        )
        assert (await _events(client, updated)).status_code == 204
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":i1", "ping", "bridge", "t1"),
            (f"inbox:{inbox_id}", "ping", "user", None),
        ]


async def test_projected_peer_note_reconciles_into_its_inbox_system_note(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        peer = _accept(writes, "op-peer", content="PR merged", origin=f"agent:{OTHER_AGENT}")
        human = _accept(writes, "op-human", content="please review")
        page = await _page(client)
        offered = {item.inbox_id: item.content for item in page.items}
        assert offered[peer].startswith("<system_note>\n") and offered[peer] != "PR merged"
        assert await _ack_all(client) == [peer, human]
        await _post_events_ok(
            client,
            _user_projection(
                offered[peer],
                turn_id="main:agy:1",
                item_id="h1.0.0",
                input_key=_operation_id(writes, peer),
            ),
            _user_projection(
                offered[human],
                turn_id="main:agy:2",
                item_id="h2.0.0",
                input_key=_operation_id(writes, human),
            ),
        )
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            items = TimelineStoreV4().read_page(conn, limit=50).items
        assert [
            (
                item.item_id,
                item.kind,
                item.note_type,
                item.source,
                item.status,
                item.meta.provider_turn_id,
                item.payload,
            )
            for item in items
        ] == [
            (
                f"inbox:{peer}",
                TimelineItemKind.SYSTEM_NOTE,
                "peer_message",
                f"agent:{OTHER_AGENT}",
                TimelineItemStatus.COMPLETED,
                "main:agy:1",
                "PR merged",
            ),
            (
                f"inbox:{human}",
                TimelineItemKind.USER_MESSAGE,
                None,
                "user",
                TimelineItemStatus.COMPLETED,
                "main:agy:2",
                "please review",
            ),
        ]
