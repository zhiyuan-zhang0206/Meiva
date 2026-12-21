"""Tests for Bridge attachment claiming, chunked download, and timeline reconciliation."""

import asyncio
import base64
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.conversation.timeline_v4 import TimelineItemKind
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_EVENTS,
    BRIDGE_PULL,
    PAIRING_HEADER,
    BridgeAttachmentWindow,
    BridgeBinding,
    BridgeEvent,
    BridgePage,
    BridgeProjection,
    format_staged_attachment_notice,
)
from base.api_contracts.harness.values import AttachmentInfo, TimelineItem
from meiva_meta_harness.agent_host.invocation.host_authority.tests.hosting_fixture import (
    record_local,
)
from meiva_meta_harness.agent_host.invocation.host_local import HostLocalNode, HostLocalWrites
from meiva_meta_harness.agent_host.invocation.host_runtime.interactions.bridge_daemon.service import (
    HostBridgeProtocol,
)
from meiva_meta_harness.agent_host.invocation.host_runtime.user_views.user_attachments import (
    AttachedReceipt,
    UserAttachments,
)
from meiva_meta_harness.browser_http.bridge.protocol import BridgeRequestError
from meiva_meta_harness.browser_http.bridge.router import create_bridge_router
from meiva_meta_harness.browser_http.external_mcp import EventHub
from meiva_meta_harness.domain.inbox.host_write import (
    InboundRequest,
    OperationKey,
    OriginPrincipal,
)
from meiva_meta_harness.domain.peer_contract.tests.ids import AGENT, CLUSTER
from meiva_meta_harness.domain.timeline.v4_store import TimelineStoreV4
from meiva_meta_harness.domain.upload_delivery.host_attachments import (
    CHUNK_BYTES,
    READ_BYTES,
    AttachmentPart,
    stage_attachment,
)

_SCOPE = BridgeBinding(
    agent_uuid=AGENT,
    binding_id="a" * 32,
    generation=1,
    provider="antigravity",
    native_session_id="fixture-cascade",
)
_AUTH = {"Authorization": "Bearer daemon-token", PAIRING_HEADER: "daemon-pairing"}


class _NoWake:
    def wake(self, agent: UUID) -> None:
        del agent


@dataclass
class _Grant:
    loop: asyncio.AbstractEventLoop
    checked: asyncio.Event = field(default_factory=asyncio.Event)

    def authenticate(self, token: str) -> str:
        if f"Bearer {token}" != _AUTH["Authorization"]:
            raise BridgeRequestError(401, "unauthorized", "Invalid Bridge daemon token")
        return "daemon-id"

    def authorize(self, binding: BridgeBinding, daemon: str, pairing: str) -> None:
        if (
            daemon != "daemon-id"
            or pairing != "daemon-pairing"
            or binding.agent_uuid != _SCOPE.agent_uuid
            or binding.binding_id != _SCOPE.binding_id
            or binding.generation != _SCOPE.generation
            or binding.provider != _SCOPE.provider
            or binding.native_session_id != _SCOPE.native_session_id
        ):
            raise BridgeRequestError(403, "binding_forbidden", "Binding not authorized")


def _fixture(path: Path) -> tuple[httpx.AsyncClient, HostLocalWrites]:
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
        create_bridge_router(HostBridgeProtocol(writes, grant.authenticate, grant.authorize), hub)
    )
    client = httpx.AsyncClient(
        base_url="http://host", transport=httpx.ASGITransport(app=app), headers=_AUTH
    )
    return client, writes


async def _post(client: httpx.AsyncClient, path: str, body: Mapping[str, object]) -> httpx.Response:
    return await client.post(path, json={**_SCOPE.model_dump(mode="json"), **body})


async def _page(client: httpx.AsyncClient) -> BridgePage:
    reply = await _post(client, BRIDGE_PULL, {"cursor": 0, "limit": 100})
    _ = reply.raise_for_status()
    return BridgePage.model_validate_json(reply.content)


def _accept(
    writes: HostLocalWrites,
    key: str,
    content: str,
    attachments: tuple[AttachmentInfo, ...] = (),
) -> int:
    payload = (
        json.dumps({"attachments": [item.model_dump(mode="json") for item in attachments]})
        if attachments
        else None
    )
    return writes.accept(
        InboundRequest(
            AGENT,
            OriginPrincipal("user"),
            OperationKey(key),
            "chat",
            content,
            payload,
            delivery=InboxDelivery.STEER,
        )
    ).receipt.inbox_id


def _user_event(
    seq: int,
    text: str,
    *,
    source: str | None = "unmatched",
    images: list[str] | None = None,
) -> BridgeEvent:
    turn_id = f"t{seq}"
    item_id = f"i{seq}"
    return BridgeEvent(
        binding_id=_SCOPE.binding_id,
        generation=_SCOPE.generation,
        event_id=str(seq),
        seq=seq,
        payload=BridgeProjection(
            provider_turn_id=turn_id,
            provider_item_id=item_id,
            position=seq,
            item=TimelineItem(
                item_id=item_id,
                kind="user_message",
                source=source,
                payload=text,
                images=images,
            ),
        ),
    )


def _stage_bytes(writes: HostLocalWrites, file_id: UUID, name: str, data: bytes) -> str:
    digest = hashlib.sha256(data).hexdigest()
    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        for offset in range(0, len(data), CHUNK_BYTES):
            chunk = data[offset : offset + CHUNK_BYTES]
            _ = stage_attachment(
                conn,
                AttachmentPart(
                    agent=AGENT,
                    id=file_id,
                    mode="stage",
                    name=name,
                    sha256=digest,
                    size=len(data),
                    offset=offset,
                    data=base64.b64encode(chunk).decode("ascii"),
                ),
            )
    return digest


async def _send_attachment_message(
    writes: HostLocalWrites,
    *,
    workspace: Path | None,
    op_key: str,
    content: str,
    attachment_ids: tuple[UUID, ...],
) -> AttachedReceipt:
    attachments = UserAttachments(
        writes=writes,
        principal=OriginPrincipal("user"),
        agent=AGENT,
        workspace=workspace,
        authorize=lambda _state: None,
    )
    body = json.dumps(
        {
            "agent": str(AGENT),
            "mode": "send",
            "content": content,
            "operation_key": op_key,
            "attachment_ids": [str(fid) for fid in attachment_ids],
        }
    ).encode()

    async def _no_quote(_quote: object) -> bool:
        return False

    result = await attachments.apply(body, check_quote=_no_quote)
    assert isinstance(result, AttachedReceipt)
    return result


async def _read_all_chunks(
    client: httpx.AsyncClient, inbox_id: int, file_id: UUID, expected_digest: str
) -> bytes:
    offset = 0
    collected = bytearray()
    while True:
        resp = await _post(
            client,
            BRIDGE_ATTACHMENT_READ,
            {"inbox_id": inbox_id, "attachment_id": str(file_id), "offset": offset},
        )
        assert resp.status_code == 200, resp.text
        window = BridgeAttachmentWindow.model_validate_json(resp.content)
        assert window.sha256 == expected_digest
        collected.extend(base64.b64decode(window.data))
        if window.next_offset is None:
            return bytes(collected)
        offset = window.next_offset


async def test_bridge_home_claims_workspace_less_attachments_and_streams_chunks(
    tmp_path: Path,
) -> None:
    client, writes = _fixture(tmp_path)
    multi_chunk_id = uuid4()
    other_file_id = uuid4()
    multi_data = b"M" * (READ_BYTES + 1234)
    other_data = b"other-inbox-secret"
    multi_digest = _stage_bytes(writes, multi_chunk_id, "bundle.bin", multi_data)
    other_digest = _stage_bytes(writes, other_file_id, "other.txt", other_data)

    with pytest.raises(OSError, match="workspace is unavailable"):
        _ = await _send_attachment_message(
            writes,
            workspace=None,
            op_key="non-bridge-send",
            content="hi",
            attachment_ids=(multi_chunk_id,),
        )

    with writes.local_turn_transaction(AGENT, write=True) as (conn, _):
        _ = conn.execute("INSERT INTO host_bridge_home VALUES (1)")

    sent_one = await _send_attachment_message(
        writes,
        workspace=None,
        op_key="bridge-empty-text",
        content="",
        attachment_ids=(multi_chunk_id,),
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    sent_two = await _send_attachment_message(
        writes,
        workspace=workspace,
        op_key="bridge-with-ws",
        content="with workspace",
        attachment_ids=(other_file_id,),
    )
    with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
        claimed = dict(conn.execute("SELECT id, claimed FROM host_chat_attachments").fetchall())
    assert claimed == {str(multi_chunk_id): 1, str(other_file_id): 1}
    assert (workspace / "uploads" / str(other_file_id) / "other.txt").read_bytes() == other_data

    async with client:
        first, second = (await _page(client)).items
        assert first.inbox_id == sent_one.result.receipt.inbox_id
        assert [a.id for a in first.attachments] == [multi_chunk_id]
        assert second.inbox_id == sent_two.result.receipt.inbox_id
        assert [a.id for a in second.attachments] == [other_file_id]

        ack = first.model_dump(exclude={"delivery_mode", "attachments"}, mode="json")
        ack["receipt"] = {"provider": "antigravity", "native_key": "att-1"}
        assert (await _post(client, BRIDGE_ACK, ack)).json() == {"already_acked": False}

        assert (
            await _read_all_chunks(client, first.inbox_id, multi_chunk_id, multi_digest)
            == multi_data
        )
        assert (
            await _read_all_chunks(client, second.inbox_id, other_file_id, other_digest)
            == other_data
        )
        assert (
            await _post(
                client,
                BRIDGE_ATTACHMENT_READ,
                {"inbox_id": first.inbox_id, "attachment_id": str(other_file_id), "offset": 0},
            )
        ).status_code == 403
        assert (
            await _post(
                client,
                BRIDGE_ATTACHMENT_READ,
                {"inbox_id": 9999, "attachment_id": str(multi_chunk_id), "offset": 0},
            )
        ).status_code == 404
        assert (
            await _post(
                client,
                BRIDGE_ATTACHMENT_READ,
                {
                    "inbox_id": first.inbox_id,
                    "attachment_id": str(multi_chunk_id),
                    "offset": len(multi_data) + 1,
                },
            )
        ).status_code == 400


async def test_attachment_reconciliation_handles_images_notices_and_preserves_native_safety(
    tmp_path: Path,
) -> None:
    client, writes = _fixture(tmp_path)
    png_info = AttachmentInfo(id=uuid4(), name="shot.png", size=128, content_type="image/png")
    pdf_info = AttachmentInfo(id=uuid4(), name="spec.pdf", size=256, content_type="application/pdf")
    pdf_notice = format_staged_attachment_notice(
        [(str(tmp_path / "bridge" / "uploads" / "spec.pdf"), "spec.pdf", "application/pdf")]
    )
    async with client:
        img_text_id = _accept(writes, "op-img-text", "look at this", (png_info,))
        img_only_id = _accept(writes, "op-img-only", "", (png_info,))
        pdf_only_id = _accept(writes, "op-pdf-only", "", (pdf_info,))
        pdf_text_id = _accept(writes, "op-pdf-text", "read spec", (pdf_info,))
        combo_id = _accept(writes, "op-combo", "review both", (png_info, pdf_info))
        text_only_id = _accept(writes, "op-text-guard", "guard text")
        pdf_guard_id = _accept(writes, "op-pdf-guard", "guard pdf", (pdf_info,))
        native_guard_id = _accept(writes, "op-native-guard", "guard native", (png_info,))
        codex_img_only_id = _accept(writes, "op-codex-img", "", (png_info,))
        _ = await _page(client)

        events = [
            _user_event(1, "look at this", images=["data:image/png;base64,aGVsbG8="]),
            _user_event(2, "", images=["data:image/png;base64,aGVsbG8="]),
            _user_event(3, pdf_notice),
            _user_event(4, f"read spec\n\n{pdf_notice}"),
            _user_event(
                5, f"review both\n\n{pdf_notice}", images=["data:image/png;base64,aGVsbG8="]
            ),
            _user_event(6, "guard text", images=["data:image/png;base64,aGVsbG8="]),
            _user_event(7, "guard pdf", images=["data:image/png;base64,aGVsbG8="]),
            _user_event(
                8, "guard native", source="native", images=["data:image/png;base64,aGVsbG8="]
            ),
            _user_event(9, f"guard text\n\n{pdf_notice}"),
            _user_event(10, "", source="bridge"),
        ]
        reply = await _post(
            client, BRIDGE_EVENTS, {"events": [e.model_dump(mode="json") for e in events]}
        )
        assert reply.json() == {"watermark": 10}

        with writes.local_turn_transaction(AGENT, write=False) as (conn, _):
            store = TimelineStoreV4()
            img_item = store.get_item_by_inbox_id(conn, img_text_id)
            assert img_item is not None and img_item.meta.attachments == (png_info,)
            page_items = [
                (item.item_id, item.meta.provider_turn_id)
                for item in store.read_page(conn, limit=50).items
                if item.kind is TimelineItemKind.USER_MESSAGE
            ]
        br_prefix = "br:" + "a" * 32
        assert page_items == [
            (f"inbox:{img_text_id}", "t1"),
            (f"inbox:{img_only_id}", "t2"),
            (f"inbox:{pdf_only_id}", "t3"),
            (f"inbox:{pdf_text_id}", "t4"),
            (f"inbox:{combo_id}", "t5"),
            (f"inbox:{text_only_id}", None),
            (f"inbox:{pdf_guard_id}", None),
            (f"inbox:{native_guard_id}", None),
            (f"{br_prefix}:t6:i6", "t6"),
            (f"{br_prefix}:t7:i7", "t7"),
            (f"{br_prefix}:t8:i8", "t8"),
            (f"{br_prefix}:t9:i9", "t9"),
            (f"inbox:{codex_img_only_id}", "t10"),
        ]
