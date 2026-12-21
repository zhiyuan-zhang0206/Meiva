from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID

import pytest

from base.agents.messages.envelope import REPLY_SOURCE
from base.api_contracts.conversation.live_timeline import LiveTimelinePage
from base.api_contracts.external_bridge.wire import (
    BridgeBinding,
    BridgeEvent,
    BridgePayload,
    BridgeProjection,
    BridgeProjectionReset,
    BridgeStatus,
)
from base.api_contracts.harness.values import TimelineItem, agent_run_status_from_attached
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.projection import (
    apply_projection,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_chat import (
    AttachedCursorStaleError,
    attached_chat_page,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.mcp_ops.attached_status import (
    AttachedRunStatusReader,
)
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
    PrincipalNotAuthorizedError,
)
from meiva_meta_harness.domain.peer_contract.authority import AuthorityState
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER

_BINDING = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    generation=3,
    provider="antigravity",
    native_session_id="selected-cascade",
)
_STAMP = datetime(2026, 12, 20, tzinfo=UTC)


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


def _writes(root: Path) -> HostLocalWrites:
    home = root / "node"
    agents_dir = home / "agents"
    (agents_dir / str(AGENT)).mkdir(parents=True)
    writes = HostLocalWrites(
        HostLocalNode(
            agents_dir,
            home / "host.db",
            CLUSTER,
            frozenset({"mini"}),
            "mini",
            False,
            2,
            Lock(),
        ),
        lambda _principal, _agent: True,
        _NoWake(),
    )
    writes.activate(AGENT)
    record_local(writes.node.host_db, writes.node.local_node, AGENT)
    return writes


def _project(writes: HostLocalWrites, seq: int, payload: BridgePayload) -> None:
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        apply_projection(
            conn,
            _BINDING,
            BridgeEvent(
                binding_id=_BINDING.binding_id,
                generation=_BINDING.generation,
                event_id=f"projection-{seq}",
                seq=seq,
                payload=payload,
            ),
        )


async def test_attached_status_reader_uses_only_the_current_projection(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    binding: BridgeBinding | None = None

    def active(_agent: UUID) -> BridgeBinding | None:
        return binding

    reader = AttachedRunStatusReader(writes, active)
    assert await reader.read_if_attached(AGENT) is None
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    assert await reader.read_if_attached(AGENT) == "unavailable"
    _project(writes, 1, BridgeStatus(status="running"))
    binding = _BINDING
    assert await reader.read_if_attached(AGENT) == "running"

    def authorize(_state: AuthorityState) -> None:
        raise PrincipalNotAuthorizedError("agent:fixture")

    with pytest.raises(PrincipalNotAuthorizedError):
        _ = await reader.read_if_attached(AGENT, authorize)
    binding = None
    assert await reader.read_if_attached(AGENT) == "unavailable"


def _item(turn: str, position: int) -> BridgeProjection:
    item_id = f"native-{position}"
    return BridgeProjection(
        provider_turn_id=turn,
        provider_item_id=item_id,
        position=position,
        item=TimelineItem(
            item_id=item_id, kind="agent_chat", payload=item_id, created_at=_STAMP.isoformat()
        ),
    )


async def test_attached_chat_materializes_only_authorized_durable_history(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
    _project(writes, 1, _item("first", 1))
    _project(writes, 2, _item("second", 2))
    _project(writes, 3, _item("second", 3))
    _project(writes, 4, BridgeStatus(status="idle"))

    async def page(before: str | None, *, authorized: bool = True) -> LiveTimelinePage:
        payload = await attached_chat_page(
            writes,
            AGENT,
            before=before,
            limit=1,
            user="user",
            authorize=(lambda _state: None) if authorized else None,
            clock=lambda: _STAMP,
            active_binding=lambda _agent: _BINDING,
        )
        assert payload is not None
        return LiveTimelinePage.model_validate_json(json.dumps(payload))

    newest = await page(None)
    assert newest.attached_run_status == "idle"
    (entry,) = newest.entries
    assert entry.entry_kind == "display_to_user"
    assert [item.payload for item in entry.native_items or ()] == ["native-2", "native-3"]
    assert newest.next_cursor is not None
    older = await page(newest.next_cursor)
    (old_entry,) = older.entries
    assert old_entry.entry_kind == "display_to_user"
    assert [item.payload for item in old_entry.native_items or ()] == ["native-1"]
    assert older.next_cursor is None

    assert (await page(None, authorized=False)).entries == ()
    _project(writes, 5, BridgeProjectionReset())
    with pytest.raises(AttachedCursorStaleError):
        _ = await page(newest.next_cursor)


def test_agent_run_status_from_attached_maps_and_rejects_unknown() -> None:
    assert agent_run_status_from_attached("running") == "running"
    assert agent_run_status_from_attached("idle") == "idling"
    assert agent_run_status_from_attached("unavailable") == "unavailable"
    with pytest.raises(ValueError, match="Unknown attached run status"):
        agent_run_status_from_attached("unknown")  # type: ignore[arg-type]


async def test_attached_chat_marks_question_reply_as_system_note(tmp_path: Path) -> None:
    writes = _writes(tmp_path)
    user = OriginPrincipal(f"user:{CLUSTER}")
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")
        _ = writes.stage_inbound(
            conn,
            InboundRequest(AGENT, user, OperationKey("chat-1"), "chat", "Normal chat"),
            target=AGENT,
        )
        _ = writes.stage_inbound(
            conn,
            InboundRequest(
                AGENT,
                user,
                OperationKey("answer-1"),
                "chat",
                'Re: question #1 "Ship?"\n\nAnswer: yes',
                json.dumps({"source": REPLY_SOURCE}),
            ),
            target=AGENT,
        )
    payload = await attached_chat_page(
        writes,
        AGENT,
        before=None,
        limit=10,
        user=user.value,
        authorize=lambda _state: None,
        clock=lambda: _STAMP,
        active_binding=lambda _agent: _BINDING,
    )
    assert payload is not None
    entries = LiveTimelinePage.model_validate_json(json.dumps(payload)).entries
    by_input = {entry.input: entry for entry in entries if entry.entry_kind != "cli_turn"}
    chat = by_input["Normal chat"]
    reply = by_input['Re: question #1 "Ship?"\n\nAnswer: yes']
    assert chat.input_source == "user"
    assert chat.input_origin == user.value
    assert reply.input_source == "other"
    assert reply.input_origin == "system"
