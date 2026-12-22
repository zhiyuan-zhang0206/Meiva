"""Exercise the daemon routes, Host ledger and SQL replay boundary together."""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from typing import Literal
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
    BridgeArp,
    BridgeBackgroundItem,
    BridgeBinding,
    BridgeBindings,
    BridgeEvent,
    BridgeHint,
    BridgePage,
    BridgePayload,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeStatus,
)
from base.api_contracts.harness.arp.events import AssistantText, InputInContext, TextDelta
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.session import BackgroundItem, BackgroundKind
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.events import (
    read_bridge_background,
    read_projected_status,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError, bridge_hint_key
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    generation=1,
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
    generation: int = 1

    def authenticate(self, token: str) -> None:
        if f"Bearer {token}" != _AUTH["Authorization"]:
            raise BridgeRequestError(401, "unauthorized", "Invalid local Meiva token")

    def authorize(self, binding: BridgeBinding) -> None:
        if binding.generation != self.generation:
            raise BridgeRequestError(409, "generation_conflict", "Stale generation")
        if (
            binding.agent_uuid != _SCOPE.agent_uuid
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
    record_local(node.host_db, node.local_node, AGENT)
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


def _event(seq: int, payload: BridgePayload, *, key: str | None = None) -> BridgeEvent:
    return BridgeEvent(
        binding_id=_SCOPE.binding_id,
        generation=_SCOPE.generation,
        event_id=str(seq) if key is None else key,
        seq=seq,
        payload=payload,
    )


async def _events(client: httpx.AsyncClient, *events: BridgeEvent) -> httpx.Response:
    return await _post(
        client, BRIDGE_EVENTS, {"events": [e.model_dump(mode="json") for e in events]}
    )


@pytest.mark.parametrize(
    "override, status",
    [
        ({"cursor": "1"}, 400),
        ({"limit": 101}, 400),
        ({"extra": True}, 400),
        ({"generation": True}, 400),
        ({"generation": 2}, 409),
        ({"agent_uuid": "00000000-0000-4000-a000-00000000f022"}, 400),
        ({"agent_uuid": "00000000-0000-7000-a000-00000000f022"}, 403),
        ({"native_session_id": "other"}, 403),
    ],
)
async def test_pull_enforces_schema_binding_and_generation(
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
        assert (await _events(client, _event(1, BridgeStatus(status="running")))).status_code == 200
        before = _accept(writes, "queued-before", InboxDelivery.QUEUE)
        assert (await _page(client)).items == []
        steer = _accept(writes, "steering")
        after = _accept(writes, "queued-after", InboxDelivery.QUEUE)
        page = await _page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in page.items] == [
            (before, InboxDelivery.QUEUE),
            (steer, InboxDelivery.STEER),
        ]
        assert (await _events(client, _event(2, BridgeStatus(status="idle")))).status_code == 200
        assert [item.inbox_id for item in (await _page(client)).items] == [before, steer, after]


def _projection(
    text: str,
    *,
    kind: Literal["user_message", "assistant_message"] = "assistant_message",
    reply_mode: Literal["naive", "prefix", "bridge"] | None = None,
) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id="native-turn",
        provider_item_id="native-item" if kind == "assistant_message" else f"native-{kind}",
        position=1 if kind == "assistant_message" else 2,
        item=TimelineItem(
            item_id="native-item",
            kind=kind,
            payload=text,
            reply_mode=reply_mode,
        ),
    )


async def test_event_replay_gap_conflict_and_projection_recovery(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    first = _event(1, _projection("reply"))
    second = _event(2, BridgeStatus(status="idle"))
    async with client:
        gap = await _events(client, first, _event(3, BridgeStatus(status="idle")))
        assert (gap.status_code, gap.json()["code"], gap.json()["watermark"]) == (
            409,
            "event_gap",
            0,
        )
        assert (await _events(client, first, second)).json() == {"watermark": 2}
        assert (await _events(client, first, second)).json() == {"watermark": 2}
        conflict = await _events(client, _event(1, _projection("different")))
        assert (conflict.status_code, conflict.json()["watermark"]) == (409, 2)
        duplicate_id = await _events(client, _event(3, BridgeStatus(status="running"), key="2"))
        assert (duplicate_id.status_code, duplicate_id.json()["code"]) == (409, "event_conflict")
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            page = TimelineStoreV4().read_page(conn, limit=10)
            assert [item.payload for item in page.items] == ["reply"]
            assert page.items[0].meta.reply_mode == "bridge"
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "idle"
        reset = _event(3, BridgeProjectionReset())
        updated = _event(4, _projection("new record"))
        user_msg = _event(5, _projection("hello from native", kind="user_message"))
        assert (await _events(client, reset, updated, user_msg)).json() == {"watermark": 5}
        assert (await _events(client, reset, updated, user_msg)).json() == {"watermark": 5}
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            page = TimelineStoreV4().read_page(conn, limit=10)
            assert [item.source for item in page.items if item.source == "projection_reset"] == [
                "projection_reset"
            ]
            assert [
                (item.payload, item.meta.reply_mode)
                for item in page.items
                if item.kind.value == "assistant_message"
            ] == [("new record", "bridge")]
            assert [
                (item.payload, item.meta.reply_mode)
                for item in page.items
                if item.kind.value == "user_message"
            ] == [("hello from native", None)]


async def test_arp_replay_retains_completed_events_and_rejects_unknown_fields(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    delta = _event(1, BridgeArp(event=TextDelta(turn_id="turn", text="partial")))
    complete = _event(2, BridgeArp(event=AssistantText(turn_id="turn", text="complete")))
    async with client:
        invalid = {
            "binding_id": _SCOPE.binding_id,
            "generation": 1,
            "event_id": "test-extra-field",
            "seq": 1,
            "payload": {
                "kind": "projection",
                "provider_turn_id": "turn",
                "provider_item_id": "item",
                "position": 1,
                "item": {"item_id": "item", "kind": "agent_chat", "payload": "reply", "extra": 1},
            },
        }
        assert (await _post(client, BRIDGE_EVENTS, {"events": [invalid]})).status_code == 400
        assert (await _events(client, delta, complete)).json() == {"watermark": 2}
        assert (await _events(client, delta, complete)).json() == {"watermark": 2}
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute("SELECT arp_event FROM host_bridge_event ORDER BY seq").fetchall()
        assert rows == [(None,), (complete.payload.model_dump_json(),)]


async def test_stream_reports_durable_watermark_and_stops_after_revoke(tmp_path: Path) -> None:
    client, writes, hub, grant = _fixture(tmp_path)
    inbox_id = _accept(writes, "pending-before-reconnect")
    query = {
        "agent_uuid": str(_SCOPE.agent_uuid),
        "binding_id": _SCOPE.binding_id,
        "provider": _SCOPE.provider,
        "native_session_id": _SCOPE.native_session_id,
        "generation": str(_SCOPE.generation),
    }
    async with client, asyncio.timeout(5):
        stream = asyncio.create_task(client.get(BRIDGE_HINTS, params=query))
        _ = await grant.checked.wait()
        grant.generation = 2
        hub.nudge(bridge_hint_key(AGENT))
        response = await stream
        assert response.status_code == 200
        [data] = [line.removeprefix("data: ") for line in response.text.splitlines() if line]
        hint = BridgeHint.model_validate_json(data)
        assert (hint.generation, hint.inbox_watermark) == (1, inbox_id)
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
                        "events": [_event(1, BridgeStatus(status="idle")).model_dump(mode="json")]
                    }
            assert (await _post(client, path, payload)).status_code == 409


def _running_background_status() -> BridgeStatus:
    return BridgeStatus(
        status="running",
        background_items=[
            BridgeBackgroundItem(
                kind="agent",
                description="Researcher (sub-1)",
                item_id="sub-1",
                active_workers_count=1,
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
        items = read_bridge_background(conn, _SCOPE.binding_id, 1)
    return tuple(item for item in items if item.pending_at(now))


async def test_bridge_status_updates_and_expires_stored_background(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    running = _running_background_status()
    async with client:
        assert (await _events(client, _event(1, running))).status_code == 200
        active = _pending(writes, now=100.0)
        assert [(item.kind, item.item_id, item.active_workers_count) for item in active] == [
            (BackgroundKind.AGENT, "sub-1", 1),
            (BackgroundKind.COMMAND, "cascade/task-8186", 0),
            (BackgroundKind.SCHEDULE, "cascade/task-10", 0),
        ]
        assert [item.item_id for item in _pending(writes, now=200.0)] == [
            "sub-1",
            "cascade/task-8186",
        ]
        assert (
            await _events(client, _event(2, BridgeStatus(status="idle", background_items=[])))
        ).status_code == 200
        assert _pending(writes, now=100.0) == ()
        # Duplicate replay does not overwrite newer state.
        assert (await _events(client, _event(1, running))).status_code == 200
        assert _pending(writes, now=100.0) == ()


async def test_bridge_status_clears_background_on_unavailable(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    running = _running_background_status()
    async with client:
        assert (await _events(client, _event(1, running))).status_code == 200
        assert len(_pending(writes, now=100.0)) == 3
        assert (
            await _events(client, _event(2, BridgeStatus(status="unavailable")))
        ).status_code == 200
        assert _pending(writes, now=100.0) == ()
        assert (await _events(client, _event(3, running))).status_code == 200
        assert len(_pending(writes, now=100.0)) == 3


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
                    has_live_schedule=True,
                    has_live_background=False,
                    active_descendants_count=2,
                ),
                BridgeBackgroundItem(
                    kind="command",
                    description="server daemon",
                    item_id="cmd-1",
                    working=False,
                    has_live_schedule=False,
                    has_live_background=True,
                ),
            ],
        )
        assert (await _events(client, _event(1, event))).status_code == 200
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "idle"
        queued = _accept(writes, "queued-while-active", InboxDelivery.QUEUE)
        page = await _page(client)
        assert [(item.inbox_id, item.delivery_mode) for item in page.items] == [
            (queued, InboxDelivery.QUEUE)
        ]
        pending = _pending(writes, now=100.0)
        assert [
            (
                item.item_id,
                item.working,
                item.has_live_schedule,
                item.has_live_background,
                item.active_descendants_count,
            )
            for item in pending
        ] == [
            ("sub-1", False, True, False, 2),
            ("cmd-1", False, False, True, 0),
        ]
        assert (
            await _events(client, _event(2, BridgeStatus(status="idle", working=True)))
        ).status_code == 200
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "running"
        _ = _accept(writes, "steering-while-working", InboxDelivery.STEER)
        blocked = _accept(writes, "queued-while-working", InboxDelivery.QUEUE)
        pulled = [item.inbox_id for item in (await _page(client)).items]
        assert blocked not in pulled
        assert (
            await _events(client, _event(3, BridgeStatus(status="unavailable", working=False)))
        ).status_code == 200
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "unavailable"
        assert _pending(writes, now=100.0) == ()


async def test_legacy_bridge_status_without_working_falls_back_to_status(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        assert (await _events(client, _event(1, BridgeStatus(status="running")))).status_code == 200
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "running"
        assert (await _events(client, _event(2, BridgeStatus(status="idle")))).status_code == 200
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            assert read_projected_status(conn, _SCOPE.binding_id, 1) == "idle"


def _user_projection(
    text: str,
    *,
    turn_id: str,
    item_id: str,
    position: int,
    source: str | None = "unmatched",
    images: list[str] | None = None,
) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        position=position,
        item=TimelineItem(
            item_id=item_id,
            kind="user_message",
            source=source,
            payload=text,
            images=images,
        ),
    )


def _work_projection(turn_id: str, item_id: str, position: int, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        position=position,
        item=TimelineItem(item_id=item_id, kind="reasoning", payload=text),
    )


async def _ack_all(client: httpx.AsyncClient, *, prefix: str = "native") -> list[int]:
    page = await _page(client)
    acked: list[int] = []
    for item in page.items:
        ack = item.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": f"{prefix}-{item.inbox_id}"}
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


async def test_idle_ui_message_reconciles_without_duplicate(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        inbox_id = _accept(writes, "op-idle", content="clean up legacy files")
        assert await _ack_all(client) == [inbox_id]
        proj = _user_projection(
            "clean up legacy files",
            turn_id="main:agy:100",
            item_id="h100.0.0",
            position=100,
        )
        assert (await _events(client, _event(1, proj))).json() == {"watermark": 1}
        assert _user_items(writes) == [
            (f"inbox:{inbox_id}", "clean up legacy files", "user", "main:agy:100")
        ]


async def _post_events_ok(client: httpx.AsyncClient, *events: BridgeEvent) -> None:
    reply = await _events(client, *events)
    _ = reply.raise_for_status()


def _timeline_order(writes: HostLocalWrites) -> list[tuple[str, str]]:
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        page = TimelineStoreV4().read_page(conn, limit=50)
    return [(item.item_id, item.kind.value) for item in page.items]


def _assistant_projection(turn_id: str, item_id: str, position: int, text: str) -> BridgeProjection:
    return BridgeProjection(
        provider_turn_id=turn_id,
        provider_item_id=item_id,
        position=position,
        item=TimelineItem(item_id=item_id, kind="assistant_message", payload=text),
    )


async def test_mid_turn_ui_message_does_not_duplicate_after_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        await _post_events_ok(
            client,
            _event(1, BridgeStatus(status="running")),
            _event(
                2,
                _user_projection(
                    "first prompt", turn_id="main:agy:10", item_id="h10.0.0", position=10
                ),
            ),
            _event(3, _work_projection("main:agy:10", "h11.0.0", 11, "step1")),
        )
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
            position=20,
        )
        await _post_events_ok(
            client,
            _event(4, _work_projection("main:agy:10", "h12.0.0", 12, "step2")),
            _event(5, _assistant_projection("main:agy:10", "h13.0.0", 13, "turn 1 reply")),
            _event(6, user_proj),
            _event(7, _work_projection("main:agy:20", "h21.0.0", 21, "step3")),
        )
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            promoted = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert promoted is not None
            promoted_seq, promoted_rev = promoted.seq, promoted.rev
            assert promoted.status is TimelineItemStatus.COMPLETED
        # Re-project after BridgeProjectionReset must stay idempotent (no dup, no re-promote).
        await _post_events_ok(
            client,
            _event(8, BridgeProjectionReset()),
            _event(9, user_proj),
        )
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            after_replay = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert after_replay is not None
            assert (after_replay.seq, after_replay.rev) == (promoted_seq, promoted_rev)
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":main:agy:10:h10.0.0", "first prompt", "unmatched", "main:agy:10"),
            (f"inbox:{inbox_id}", "dispatch a worker", "user", "main:agy:20"),
        ]
        br_prefix = "br:" + "a" * 32
        assert _timeline_order(writes)[:6] == [
            (f"{br_prefix}:main:agy:10:h10.0.0", "user_message"),
            (f"{br_prefix}:main:agy:10:h11.0.0", "reasoning"),
            (f"{br_prefix}:main:agy:10:h12.0.0", "reasoning"),
            (f"{br_prefix}:main:agy:10:h13.0.0", "assistant_message"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:main:agy:20:h21.0.0", "reasoning"),
        ]


async def test_mid_turn_steer_promotes_between_worked_steps(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        await _post_events_ok(
            client,
            _event(1, BridgeStatus(status="running")),
            _event(
                2,
                _user_projection("first", turn_id="main:agy:1", item_id="h1.0.0", position=1),
            ),
            _event(3, _work_projection("main:agy:1", "h2.0.0", 2, "worked 1")),
        )
        inbox_id = _accept(writes, "op-steer", content="steer now")
        assert await _ack_all(client) == [inbox_id]
        # Worked 1b arrives before provider injects the steer; Worked 2 + Assistant 1 follow it.
        await _post_events_ok(
            client,
            _event(4, _work_projection("main:agy:1", "h3.0.0", 3, "worked 1b")),
            _event(
                5,
                _user_projection("steer now", turn_id="main:agy:1", item_id="h4.0.0", position=4),
            ),
            _event(6, _work_projection("main:agy:1", "h5.0.0", 5, "worked 2")),
            _event(7, _assistant_projection("main:agy:1", "h6.0.0", 6, "done")),
        )
        br_prefix = "br:" + "a" * 32
        assert _timeline_order(writes) == [
            (f"{br_prefix}:main:agy:1:h1.0.0", "user_message"),
            (f"{br_prefix}:main:agy:1:h2.0.0", "reasoning"),
            (f"{br_prefix}:main:agy:1:h3.0.0", "reasoning"),
            (f"inbox:{inbox_id}", "user_message"),
            (f"{br_prefix}:main:agy:1:h5.0.0", "reasoning"),
            (f"{br_prefix}:main:agy:1:h6.0.0", "assistant_message"),
        ]


async def test_consecutive_mid_turn_messages_and_identical_text_preserve_all_inputs(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        assert (await _events(client, _event(1, BridgeStatus(status="running")))).status_code == 200
        first = _accept(writes, "op-1", content="steer one")
        second = _accept(writes, "op-2", content="steer two")
        dup_a = _accept(writes, "op-dup-a", content="ok")
        dup_b = _accept(writes, "op-dup-b", content="ok")
        assert await _ack_all(client) == [first, second, dup_a, dup_b]

        events = [
            _event(2, _work_projection("main:agy:1", "h2.0.0", 2, "still working")),
            _event(
                3,
                _user_projection(
                    "steer one", turn_id="main:agy:10", item_id="h10.0.0", position=10
                ),
            ),
            _event(
                4,
                _user_projection(
                    "steer two", turn_id="main:agy:20", item_id="h20.0.0", position=20
                ),
            ),
            _event(
                5, _user_projection("ok", turn_id="main:agy:30", item_id="h30.0.0", position=30)
            ),
            _event(
                6, _user_projection("ok", turn_id="main:agy:40", item_id="h40.0.0", position=40)
            ),
        ]
        assert (await _events(client, *events)).json() == {"watermark": 6}
        assert _user_items(writes) == [
            (f"inbox:{first}", "steer one", "user", "main:agy:10"),
            (f"inbox:{second}", "steer two", "user", "main:agy:20"),
            (f"inbox:{dup_a}", "ok", "user", "main:agy:30"),
            (f"inbox:{dup_b}", "ok", "user", "main:agy:40"),
        ]


async def test_native_message_and_matching_desktop_echo_are_not_suppressed(tmp_path: Path) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        # 1. Pure native Antigravity message (never in Meiva inbox) projects normally.
        native_only = _user_projection(
            "typed in antigravity",
            turn_id="main:agy:1",
            item_id="h1.0.0",
            position=1,
        )
        # 2. Meiva UI sends "ok", then user ALSO types "ok" in Antigravity desktop.
        inbox_id = _accept(writes, "op-ok", content="ok")
        assert await _ack_all(client) == [inbox_id]
        # 3. Proven-native message (source="native") matching a pending Meiva inbox item is kept.
        pending_id = _accept(writes, "op-same", content="same text")
        _ = await _page(client)  # creates offer without ack
        proven_native = _user_projection(
            "same text",
            turn_id="main:agy:4",
            item_id="h4.0.0",
            position=4,
            source="native",
        )
        # 4. Image-bearing projection matching text-only Meiva inbox item is kept.
        image_input = _user_projection(
            "same text",
            turn_id="main:agy:5",
            item_id="h5.0.0",
            position=5,
            images=["data:image/png;base64,aGVsbG8="],
        )
        events = [
            _event(1, native_only),
            _event(2, _user_projection("ok", turn_id="main:agy:2", item_id="h2.0.0", position=2)),
            _event(3, _user_projection("ok", turn_id="main:agy:3", item_id="h3.0.0", position=3)),
            _event(4, proven_native),
            _event(5, image_input),
        ]
        assert (await _events(client, *events)).json() == {"watermark": 5}
        assert _user_items(writes) == [
            (f"inbox:{pending_id}", "same text", "user", None),
            (
                "br:" + "a" * 32 + ":main:agy:1:h1.0.0",
                "typed in antigravity",
                "unmatched",
                "main:agy:1",
            ),
            (f"inbox:{inbox_id}", "ok", "user", "main:agy:2"),
            ("br:" + "a" * 32 + ":main:agy:3:h3.0.0", "ok", "unmatched", "main:agy:3"),
            ("br:" + "a" * 32 + ":main:agy:4:h4.0.0", "same text", "native", "main:agy:4"),
            ("br:" + "a" * 32 + ":main:agy:5:h5.0.0", "same text", "unmatched", "main:agy:5"),
        ]


async def test_projection_before_ack_completes_cleanly_and_strips_whitespace(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        inbox_id = _accept(writes, "op-race", content="hello race\n")
        (offered,) = (await _page(client)).items
        # Antigravity emits stripped USER_INPUT before POST /bridge/v1/inbox/ack arrives.
        proj = _user_projection(
            "hello race",
            turn_id="main:agy:9",
            item_id="h9.0.0",
            position=9,
        )
        assert (await _events(client, _event(1, proj))).json() == {"watermark": 1}
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert item is not None
            assert item.status is TimelineItemStatus.COMPLETED
        ack = offered.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": "race-key"}
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": False}
        assert _user_items(writes) == [(f"inbox:{inbox_id}", "hello race\n", "user", "main:agy:9")]


async def test_updating_existing_projected_user_item_does_not_steal_later_inbox_row(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        # First a native message "ping" is inserted at br:...:t1:i1.
        initial = _user_projection("ping", turn_id="t1", item_id="i1", position=1)
        assert (await _events(client, _event(1, initial))).json() == {"watermark": 1}
        # Later the user sends "ping" via Meiva UI.
        inbox_id = _accept(writes, "op-ping", content="ping")
        assert await _ack_all(client) == [inbox_id]
        # Re-emitting an update for the existing native item_id must update t1:i1, not inbox:<id>.
        updated = _user_projection("ping", turn_id="t1", item_id="i1", position=1, source="bridge")
        assert (await _events(client, _event(2, updated))).json() == {"watermark": 2}
        assert _user_items(writes) == [
            ("br:" + "a" * 32 + ":t1:i1", "ping", "bridge", "t1"),
            (f"inbox:{inbox_id}", "ping", "user", None),
        ]


async def test_bridge_input_in_context_completes_and_promotes_unmatched_ack(
    tmp_path: Path,
) -> None:
    client, writes, _hub, _grant = _fixture(tmp_path)
    async with client:
        inbox_id = _accept(writes, "op-unmatched", content="original UI text")
        (offered,) = (await _page(client)).items
        ack = offered.model_dump(exclude={"content", "delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": "unmatched-key"}
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": False}
        await _post_events_ok(
            client,
            _event(
                1,
                _user_projection(
                    "Native opening", turn_id="main:agy:1", item_id="h1.0.0", position=1
                ),
            ),
            _event(
                2,
                _assistant_projection("main:agy:1", "h2.0.0", 2, "Bridge-pushed reply"),
            ),
            _event(
                3,
                BridgeArp(
                    event=InputInContext(offered.operation_id, "main:agy:1", _SCOPE.generation)
                ),
            ),
        )
        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            item = TimelineStoreV4().get_item_by_inbox_id(conn, inbox_id)
            assert item is not None and item.status is TimelineItemStatus.COMPLETED
        br_prefix = "br:" + "a" * 32
        assert _timeline_order(writes) == [
            (f"{br_prefix}:main:agy:1:h1.0.0", "user_message"),
            (f"{br_prefix}:main:agy:1:h2.0.0", "assistant_message"),
            (f"inbox:{inbox_id}", "user_message"),
        ]


# Antigravity projects every USER_INPUT as `unmatched`; Codex and Claude Code project an input
# they delivered as `bridge`. Either way a peer note must land on its own inbox row.
@pytest.mark.parametrize("projected_source", ["unmatched", "bridge"])
async def test_projected_peer_note_reconciles_into_its_inbox_system_note(
    tmp_path: Path, projected_source: str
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
            _event(
                1,
                _user_projection(
                    offered[peer],
                    turn_id="main:agy:1",
                    item_id="h1.0.0",
                    position=1,
                    source=projected_source,
                ),
            ),
            _event(
                2,
                _user_projection(
                    offered[human],
                    turn_id="main:agy:2",
                    item_id="h2.0.0",
                    position=2,
                    source=projected_source,
                ),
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
