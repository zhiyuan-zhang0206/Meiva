from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import httpx
import pytest

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    PAIRING_HEADER,
    BridgeAck,
    BridgeBinding,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgeProjection,
    BridgeProjectionReset,
    BridgePull,
    BridgeStatus,
)
from base.api_contracts.harness.values import AttachedRunStatus
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient
from meiva_meta_harness.external_bridge.core.state import open_state

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000001"),
    binding_id="a" * 32,
    generation=2,
    provider="antigravity",
    native_session_id="cascade-example",
)
_ITEM = BridgeInboxItem(
    inbox_id=2, operation_id="unique-op", content="Please review", delivery_mode=InboxDelivery.STEER
)


class _Host:
    requests: list[BridgeAck]
    events: list[BridgeEvents]
    pulls: list[int]
    drop_ack_reply: bool
    watermark: int

    def __init__(self) -> None:
        self.requests = []
        self.events = []
        self.pulls = []
        self.drop_ack_reply = False
        self.watermark = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers[PAIRING_HEADER] == "fixture-pairing"
        assert request.headers["Authorization"] == "Bearer fixture-daemon"
        match request.url.path:
            case str(path) if path == BRIDGE_HINTS:
                assert request.url.params["generation"] == str(_BINDING.generation)
                hint = BridgeHint(
                    binding_id=_BINDING.binding_id,
                    generation=_BINDING.generation,
                    inbox_watermark=_ITEM.inbox_id,
                    event_watermark=self.watermark,
                )
                return httpx.Response(200, text=f"data: {hint.model_dump_json()}\n\n")
            case str(path) if path == BRIDGE_PULL:
                query = BridgePull.model_validate_json(request.content)
                self.pulls.append(query.cursor)
                assert query.agent_uuid == _BINDING.agent_uuid
                page = BridgePage(items=[_ITEM], next_cursor=None)
                return httpx.Response(200, content=page.model_dump_json())
            case str(path) if path == BRIDGE_ACK:
                ack = BridgeAck.model_validate_json(request.content)
                assert ack.content == _ITEM.content
                assert ack.operation_id == _ITEM.operation_id
                assert ack.generation == _BINDING.generation
                self.requests.append(ack)
                if self.drop_ack_reply:
                    raise httpx.ReadTimeout("Host ACK response was lost")
                return httpx.Response(200, json={"already_acked": len(self.requests) > 1})
            case str(path) if path == BRIDGE_EVENTS:
                query = BridgeEvents.model_validate_json(request.content)
                self.events.append(query)
                if query.events[0].seq != self.watermark + 1:
                    return httpx.Response(
                        409, json={"code": "event_gap", "watermark": self.watermark}
                    )
                self.watermark = query.events[-1].seq
                return httpx.Response(200, json={"watermark": self.watermark})
            case _:
                raise AssertionError(request.url.path)


@contextmanager
def _sender(root: Path, http: httpx.AsyncClient) -> Generator[AttachedSender]:
    bridge = BridgeClient(
        "https://host.example/bridge/v1",
        _BINDING,
        lambda: "fixture-daemon",
        "fixture-pairing",
        http,
    )

    async def send(text: str, key: str) -> None:
        assert text == _ITEM.content
        with (root / "calls").open("a") as log:
            _ = log.write(f"{key}\n")

    async def observe() -> tuple[AttachedRunStatus, frozenset[str]]:
        return "idle", frozenset()

    state = open_state(root / "state.db", _BINDING, darwin=False)
    yield AttachedSender(bridge, state, AntigravityRecord(root / "record.jsonl"), send, observe)


async def test_lost_host_ack_retries_exactly_after_restart(tmp_path: Path) -> None:
    host = _Host()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            host.drop_ack_reply = True
            with pytest.raises(httpx.ReadTimeout):
                await sender.sweep(frozenset())
        host.drop_ack_reply = False
        with _sender(tmp_path, http) as restarted:
            await restarted.sweep(frozenset())
            (hint,) = [hint async for hint in restarted.bridge.hints()]
            assert hint.inbox_watermark == _ITEM.inbox_id
    (first, replay) = host.requests
    assert first == replay
    assert (tmp_path / "calls").read_text().splitlines() == [first.receipt.native_key]
    assert host.pulls == [0, 0]


async def test_uncertain_native_send_requires_evidence_before_ack(tmp_path: Path) -> None:
    host = _Host()
    calls: list[str] = []

    async def drop_reply(_text: str, key: str) -> None:
        calls.append(key)
        raise httpx.ReadTimeout("The app response was lost")

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            sender.send = drop_reply
            await sender.sweep(frozenset())
            await sender.sweep(frozenset())
            assert host.requests == []
            (key,) = calls
            await sender.sweep(frozenset({key}))
    (acked,) = host.requests
    assert calls == [acked.receipt.native_key]


async def test_projection_reconciles_from_host_watermark_after_local_checkpoint_loss(
    tmp_path: Path,
) -> None:
    host = _Host()
    host.watermark = 3
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        with _sender(tmp_path, http) as sender:
            await sender.publish_projection("idle")
            assert sender.state.checkpoint().seq == 4
            await sender.publish_projection("idle")
            assert sender.state.pending(limit=10) == []
    assert [event.seq for batch in host.events for event in batch.events] == [1, 4, 5]
    assert isinstance(host.events[1].events[0].payload, BridgeProjectionReset)
    assert isinstance(host.events[-1].events[-1].payload, BridgeStatus)


def test_native_projection_waits_for_complete_rows_and_resets_on_replacement(
    tmp_path: Path,
) -> None:
    record = tmp_path / "record.jsonl"
    projection = AntigravityRecord(record)
    row = (
        '{"type":"PLANNER_RESPONSE","status":"DONE","content":"Selected native reply",'
        '"tool_calls":[],"created_at":"2026-12-20T08:00:00Z"}'
    )
    _ = record.write_text(row)
    state = open_state(tmp_path / "bridge.db", _BINDING, darwin=False)
    point = state.checkpoint()
    _, payloads, _ = projection.read(point)
    assert payloads == []
    with record.open("a") as stream:
        _ = stream.write("\n")
    point, payloads, _ = projection.read(point)
    (item,) = payloads
    assert isinstance(item, BridgeProjection)
    assert item.item.kind == "assistant_message"
    assert item.item.payload == "Selected native reply"
    state.stage(point, payloads)
    detached = tmp_path / "detached.jsonl"
    _ = detached.write_text(row.replace("Selected native reply", "A different reply") + "\n")
    _ = detached.replace(record)
    _, reset_payloads, _ = projection.read(replace(point, seq=state.checkpoint().seq))
    reset, replacement = reset_payloads
    assert isinstance(reset, BridgeProjectionReset)
    assert isinstance(replacement, BridgeProjection)
    assert replacement.position == item.position
    assert replacement.item.payload == "A different reply"
