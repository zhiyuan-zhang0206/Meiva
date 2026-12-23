"""Inputs that the Bridge puts into an Antigravity Cascade complete their Inbox rows.

A real Bridge sender and session talk to a real Host Bridge API and SQLite; only the app is
simulated, in the shapes of its record and its steps endpoint.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from uuid import UUID

import httpx
from fastapi import FastAPI
from pydantic import TypeAdapter

from base.api_contracts.conversation.inbox_kind import InboxKind
from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.boundary.untyped import object_sequence
from base.lm.harness.antigravity.rpc import AntigravityServer
from base.lm.pricing.archive import load_price_book
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.hosted.rows import Runner
from meiva_meta_harness.agent_host.invocation.hosted.tests.hosting_fixture import record_hosted
from meiva_meta_harness.agent_host.invocation.settlement.model_calls import RecordedCallBooks
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER, OTHER_AGENT
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.antigravity_session import AntigravitySession
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.tests.antigravity_fixture import FakeApp

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    provider="antigravity",
    native_session_id="cascade-example",
)
_PEER = f"agent:{OTHER_AGENT}"
_NOTE = "<system_note>\nMessage from a peer: the build is green.\n</system_note>"


_ROWS: TypeAdapter[list[tuple[str, str]]] = TypeAdapter(list[tuple[str, str]])


def _now() -> datetime:
    return datetime(2026, 12, 20, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _host(root: Path) -> tuple[HostLocalWrites, FastAPI]:
    node = HostLocalNode(
        root, root / "host.db", CLUSTER, frozenset({"mini"}), "mini", False, 2, Lock()
    )
    (root / str(AGENT)).mkdir()
    writes = HostLocalWrites(node, lambda _origin, agent: agent == AGENT, _NoWake())
    writes.activate(AGENT)
    record_hosted(node.host_db, AGENT, runner=Runner.BRIDGE)
    api = FastAPI()
    protocol = HostBridgeProtocol(
        writes,
        lambda _token: None,
        lambda _binding: None,
        lambda: [_SCOPE],
        RecordedCallBooks(writes, load_price_book()),
        _now,
    )
    api.include_router(create_bridge_router(protocol, EventHub(clock=_now)))
    return writes, api


@asynccontextmanager
async def _bridge(root: Path, api: FastAPI, app: FakeApp) -> AsyncGenerator[AttachedSender]:
    """One Bridge process: what it has read is gone when it ends."""
    server = AntigravityServer("127.0.0.1:4100", "fixture-csrf")

    async def connect() -> AntigravityServer:
        return server

    async with (
        httpx.AsyncClient(transport=httpx.ASGITransport(app=api)) as host,
        httpx.AsyncClient(transport=httpx.MockTransport(app.handle)) as rpc,
    ):
        session = AntigravitySession(app.cascade, rpc, connect, server=server)
        yield AttachedSender(
            BridgeClient(
                BridgeHost("http://127.0.0.1/bridge/v1", lambda: "token", host),
                _SCOPE,
                Path("/fixture-home"),
            ),
            root / "uploads",
            AntigravityRecord(app.record, session_id=app.cascade),
            session.send,
            session.observe,
        )


def _app(root: Path) -> FakeApp:
    record = root / "record.jsonl"
    record.touch()
    return FakeApp(record, _SCOPE.native_session_id)


def _accept(writes: HostLocalWrites, content: str, origin: str = "user") -> int:
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal(origin),
            OperationKey(sha256(f"{origin}:{content}".encode()).hexdigest()),
            InboxKind.PEER if origin.startswith("agent:") else InboxKind.USER,
            content,
        )
    ).receipt.inbox_id


def _inputs(writes: HostLocalWrites) -> list[tuple[str, str]]:
    """The timeline's input rows: Inbox rows and record rows that show as user bubbles."""
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        rows = conn.execute(
            "SELECT item_id, status FROM timeline_items "
            "WHERE item_id LIKE 'inbox:%' OR kind = 'user_message' ORDER BY item_id"
        ).fetchall()
    return _ROWS.validate_python(object_sequence(rows))


def _completed(*inbox_ids: int) -> list[tuple[str, str]]:
    return [(f"inbox:{inbox_id}", "completed") for inbox_id in inbox_ids]


def _pending(*inbox_ids: int) -> list[tuple[str, str]]:
    return [(f"inbox:{inbox_id}", "pending") for inbox_id in inbox_ids]


async def test_a_user_message_and_a_peer_note_complete_their_inbox_rows(tmp_path: Path) -> None:
    writes, api = _host(tmp_path)
    app = _app(tmp_path)
    sent = (_accept(writes, "Please review"), _accept(writes, _NOTE, _PEER))
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
        await bridge.sync()
    assert len(app.sent) == 2
    assert _inputs(writes) == _completed(*sent)


async def test_an_input_written_after_the_steps_were_read_waits_for_the_next_read(
    tmp_path: Path,
) -> None:
    writes, api = _host(tmp_path)
    app = _app(tmp_path)
    app.hold = True
    sent = _accept(writes, "Please review")
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
        app.take_after_steps = True
        await bridge.sync()
        assert app.queued == []
        assert _inputs(writes) == _pending(sent)
        await bridge.sync()
    assert _inputs(writes) == _completed(sent)


async def test_a_restarted_bridge_links_an_input_that_left_the_tail_window(
    tmp_path: Path,
) -> None:
    writes, api = _host(tmp_path)
    app = _app(tmp_path)
    sent = (_accept(writes, "Please review"), _accept(writes, _NOTE, _PEER))
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
    assert _inputs(writes) == _pending(*sent)
    app.work(250)
    app.offsets.clear()
    async with _bridge(tmp_path, api, app) as restarted:
        await restarted.sync()
        await restarted.sync()
        # Read from the start once, then only the tail.
        assert app.offsets == [0, len(app.steps) - 100]
        assert _inputs(writes) == _completed(*sent)
        # A gap wider than the tail window is read from where the last read ended.
        read_to = len(app.steps)
        later = _accept(writes, "Later")
        await restarted.sync()
        app.work(150)
        app.offsets.clear()
        await restarted.sync()
    assert app.offsets[0] <= read_to + 2
    assert _inputs(writes) == _completed(*sent, later)
    assert len(app.sent) == 3


async def test_a_message_typed_in_the_app_shows_as_the_user(tmp_path: Path) -> None:
    writes, api = _host(tmp_path)
    app = _app(tmp_path)
    app.take("Typed by hand")
    app.take("Typed in the app, which gave it an id of its own", "app-issued-id")
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
    assert [status for _, status in _inputs(writes)] == ["completed", "completed"]
    assert all(item_id.startswith(f"br:{_SCOPE.binding_id}:") for item_id, _ in _inputs(writes))


async def test_unread_steps_delay_an_input_and_never_send_it_twice(tmp_path: Path) -> None:
    writes, api = _host(tmp_path)
    app = _app(tmp_path)
    app.hold = True
    sent = _accept(writes, "Please review")
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
        app.take_queued()
        app.steps_fail = True
        await bridge.sync()
        assert _inputs(writes) == _pending(sent)
        app.steps_fail = False
        await bridge.sync()
    assert _inputs(writes) == _completed(sent)

    other = _accept(writes, "Second")
    app.hold = False
    async with _bridge(tmp_path, api, app) as bridge:
        await bridge.sync()
    # A new process that cannot read the steps does not know what the app holds: it sends nothing.
    third = _accept(writes, "Third")
    app.steps_fail = True
    async with _bridge(tmp_path, api, app) as blind:
        await blind.sync()
        assert len(app.sent) == 2
        app.steps_fail = False
        await blind.sync()
        await blind.sync()
    assert len(app.sent) == 3
    assert _inputs(writes) == _completed(sent, other, third)
