"""Tests for Bridge attachment download, verification, and Antigravity/Codex delivery."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import stat
from collections.abc import Callable, Mapping, Sequence
from io import BytesIO
from pathlib import Path
from typing import cast
from uuid import UUID, uuid4

import httpx
import pytest
from PIL import Image

from base.api_contracts.conversation.inbox_delivery import InboxDelivery
from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_NOTICE_HEADER,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_PULL,
    BridgeAck,
    BridgeAttachmentRead,
    BridgeAttachmentWindow,
    BridgeBinding,
    BridgeInboxItem,
    BridgePage,
)
from base.api_contracts.harness.arp.commands import MAX_IMAGE_BYTES
from base.api_contracts.harness.values import AttachedRunStatus, AttachmentInfo
from base.lm.harness.antigravity.rpc import (
    AntigravityMedia,
    AntigravityServer,
    HttpAgyConversationPort,
)
from base.lm.harness.codex.daemon_transport import DaemonAppServer
from base.lm.harness.codex.desktop import DesktopSession
from base.lm.harness.codex.frames import JsonObject
from meiva_meta_harness.external_bridge.core.antigravity_record import AntigravityRecord
from meiva_meta_harness.external_bridge.core.attached_sender import AttachedSender
from meiva_meta_harness.external_bridge.core.bridge_client import BridgeClient, BridgeHost
from meiva_meta_harness.external_bridge.core.codex_driver import CodexDriver
from meiva_meta_harness.external_bridge.core.codex_reading import CodexReading
from meiva_meta_harness.external_bridge.core.codex_sender import CodexSender

_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000009"),
    binding_id="c" * 32,
    provider="antigravity",
    native_session_id="cascade-attachments",
)
_CODEX_BINDING = BridgeBinding(
    agent_uuid=UUID("0190a000-0000-7000-8000-000000000010"),
    binding_id="d" * 32,
    provider="codex",
    native_session_id="thread-attachments",
)

# A lost connection, a file that is gone, a Host error.
_FAILURES = (0, 404, 500)


def _png_bytes(size: tuple[int, int] = (16, 16)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", size, (40, 100, 220)).save(buf, format="PNG")
    return buf.getvalue()


class _AttachmentHost:
    def __init__(
        self,
        items: list[BridgeInboxItem],
        blobs: dict[UUID, tuple[AttachmentInfo, bytes]],
        *,
        chunk_size: int = 1024 * 1024,
        corrupt_digest: bool = False,
        fail_read: int | None = None,
    ) -> None:
        self.items = items
        self.blobs = blobs
        self.chunk_size = chunk_size
        self.corrupt_digest = corrupt_digest
        self.fail_read = fail_read
        self.acks: list[BridgeAck] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == BRIDGE_PULL:
            page = BridgePage(items=self.items, next_cursor=None)
            return httpx.Response(200, content=page.model_dump_json())
        if request.url.path == BRIDGE_ACK:
            ack = BridgeAck.model_validate_json(request.content)
            self.acks.append(ack)
            return httpx.Response(200, json={"already_acked": False})
        if request.url.path == BRIDGE_ATTACHMENT_READ:
            if self.fail_read is not None:
                if self.fail_read:
                    return httpx.Response(self.fail_read)
                raise httpx.ReadError("simulated network error")
            req = BridgeAttachmentRead.model_validate_json(request.content)
            info, data = self.blobs[req.attachment_id]
            chunk = data[req.offset : req.offset + self.chunk_size]
            end = req.offset + len(chunk)
            digest = hashlib.sha256(data).hexdigest()
            if self.corrupt_digest:
                digest = "0" * 64
            window = BridgeAttachmentWindow(
                id=info.id,
                name=info.name,
                size=len(data),
                content_type=info.content_type,
                sha256=digest,
                data=base64.b64encode(chunk).decode("ascii"),
                next_offset=end if end < len(data) else None,
            )
            return httpx.Response(200, content=window.model_dump_json())
        raise AssertionError(request.url.path)


def _client(binding: BridgeBinding, http: httpx.AsyncClient) -> BridgeClient:
    return BridgeClient(
        BridgeHost("https://host.example/bridge/v1", lambda: "tok", http),
        binding,
        Path("/fixture-home"),
    )


async def test_bridge_client_read_attachment_streams_verifies_and_sets_perms(
    tmp_path: Path,
) -> None:
    file_id = uuid4()
    payload = b"chunked-data-" * 300_000
    info = AttachmentInfo(
        id=file_id, name="report.bin", size=len(payload), content_type="application/octet-stream"
    )
    host = _AttachmentHost([], {file_id: (info, payload)}, chunk_size=1024 * 1024)
    uploads_dir = tmp_path / "uploads"
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        client = _client(_BINDING, http)
        staged = await client.read_attachment(1, file_id, uploads_dir=uploads_dir)
        assert staged.path == uploads_dir / str(file_id) / "report.bin"
        assert staged.path.read_bytes() == payload
        assert stat.S_IMODE(uploads_dir.stat().st_mode) == 0o700
        assert stat.S_IMODE(staged.path.parent.stat().st_mode) == 0o700
        assert stat.S_IMODE(staged.path.stat().st_mode) == 0o600
        # Retry against matching staged file succeeds idempotently.
        second = await client.read_attachment(1, file_id, uploads_dir=uploads_dir)
        assert second.path == staged.path

    bad_host = _AttachmentHost([], {file_id: (info, payload)}, corrupt_digest=True)
    bad_dir = tmp_path / "bad-uploads"
    async with httpx.AsyncClient(transport=httpx.MockTransport(bad_host.handle)) as http:
        client = _client(_BINDING, http)
        with pytest.raises(ValueError, match="SHA-256"):
            _ = await client.read_attachment(1, file_id, uploads_dir=bad_dir)
        assert list((bad_dir / str(file_id)).iterdir()) == []

    dot_id = uuid4()
    dot_info = AttachmentInfo(id=dot_id, name="..", size=4, content_type="application/octet-stream")
    dot_host = _AttachmentHost([], {dot_id: (dot_info, b"test")})
    async with httpx.AsyncClient(transport=httpx.MockTransport(dot_host.handle)) as http:
        client = _client(_BINDING, http)
        with pytest.raises(ValueError, match="filename"):
            _ = await client.read_attachment(1, dot_id, uploads_dir=tmp_path / "dot-uploads")


async def test_antigravity_rpc_send_user_message_encodes_media() -> None:
    captured: list[dict[str, object]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/SendUserCascadeMessage")
        body = cast(dict[str, object], json.loads(request.content))
        captured.append(body)
        return httpx.Response(200, json={})

    server = AntigravityServer("127.0.0.1:4242", "csrf")
    media = (
        AntigravityMedia(
            mime_type="image/png",
            inline_data_base64=base64.b64encode(_png_bytes()).decode("ascii"),
            display_name="shot.png",
        ),
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        port = HttpAgyConversationPort(server=server, http_client=http, timeout_s=5)
        _ = await port.send_user_message("c-1", "", client_message_id="k1", media=media)
        _ = await port.send_user_message("c-1", "Look", client_message_id="k2", media=media)

    assert "items" not in captured[0]
    assert captured[0]["media"] == [
        {
            "mimeType": "image/png",
            "inlineData": media[0].inline_data_base64,
            "displayName": "shot.png",
        }
    ]
    assert captured[1]["items"] == [{"text": "Look"}]
    assert captured[1]["media"] == captured[0]["media"]


async def test_attached_sender_delivers_images_natively_and_files_as_staged_notice(
    tmp_path: Path,
) -> None:
    png = _png_bytes()
    png_info = AttachmentInfo(id=uuid4(), name="shot.png", size=len(png), content_type="image/png")
    pdf = b"%PDF-1.4 fixture"
    pdf_info = AttachmentInfo(
        id=uuid4(), name="spec.pdf", size=len(pdf), content_type="application/pdf"
    )
    oversized = b"0" * (MAX_IMAGE_BYTES + 1)
    big_info = AttachmentInfo(
        id=uuid4(), name="huge.png", size=len(oversized), content_type="image/png"
    )
    spoofed = b"not-actually-a-png"
    spoof_info = AttachmentInfo(
        id=uuid4(), name="fake.png", size=len(spoofed), content_type="image/png"
    )
    item = BridgeInboxItem(
        inbox_id=5,
        operation_id="op-media",
        content="Review these",
        delivery_mode=InboxDelivery.STEER,
        attachments=(png_info, pdf_info, big_info, spoof_info),
    )
    blobs = {
        png_info.id: (png_info, png),
        pdf_info.id: (pdf_info, pdf),
        big_info.id: (big_info, oversized),
        spoof_info.id: (spoof_info, spoofed),
    }
    host = _AttachmentHost([item], blobs)
    sent_text: list[str] = []
    sent_media: list[tuple[AntigravityMedia, ...]] = []

    async def send(text: str, _key: str) -> None:
        sent_text.append(text)

    async def send_with_media(text: str, _key: str, media: Sequence[AntigravityMedia]) -> None:
        sent_text.append(text)
        sent_media.append(tuple(media))

    async def observe() -> tuple[AttachedRunStatus, Mapping[int, str]]:
        return "idle", {}

    state_dir = tmp_path / "agy-state"
    state_dir.mkdir()
    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        sender = AttachedSender(
            _client(_BINDING, http),
            state_dir / "uploads",
            AntigravityRecord(state_dir / "record.jsonl", session_id=_BINDING.native_session_id),
            send,
            observe,
            send_media=send_with_media,
        )
        await sender.sweep(frozenset())

    assert len(sent_media) == 1
    assert len(sent_media[0]) == 1
    assert sent_media[0][0].mime_type == "image/png"
    assert sent_media[0][0].display_name == "shot.png"
    assert sent_media[0][0].inline_data_base64 == base64.b64encode(png).decode("ascii")
    assert (state_dir / "uploads" / str(png_info.id) / "shot.png").read_bytes() == png
    (delivered_text,) = sent_text
    assert delivered_text.startswith("Review these\n\n" + BRIDGE_ATTACHMENT_NOTICE_HEADER)
    assert "spec.pdf" in delivered_text
    assert "huge.png" in delivered_text
    assert "fake.png" in delivered_text
    assert "shot.png" not in delivered_text
    assert len(host.acks) == 1


@pytest.mark.parametrize("failure", _FAILURES)
async def test_attached_sender_sends_once_the_download_works(tmp_path: Path, failure: int) -> None:
    pdf_info = AttachmentInfo(id=uuid4(), name="a.pdf", size=3, content_type="application/pdf")
    item = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-fail",
        content="See attached",
        delivery_mode=InboxDelivery.STEER,
        attachments=(pdf_info,),
    )
    host = _AttachmentHost([item], {pdf_info.id: (pdf_info, b"pdf")}, fail_read=failure)
    sent: list[str] = []

    async def send(_text: str, key: str) -> None:
        sent.append(key)

    async def observe() -> tuple[AttachedRunStatus, Mapping[int, str]]:
        return "idle", {}

    async with httpx.AsyncClient(transport=httpx.MockTransport(host.handle)) as http:
        sender = AttachedSender(
            _client(_BINDING, http),
            tmp_path / "uploads",
            AntigravityRecord(tmp_path / "record.jsonl", session_id=_BINDING.native_session_id),
            send,
            observe,
        )
        await sender.sweep(frozenset())
        assert (sent, host.acks) == ([], [])
        host.fail_read = None
        await sender.sweep(frozenset())

    assert sent == ["op-fail"]
    assert len(host.acks) == 1


class _FakeCodexTransport:
    def __init__(self) -> None:
        self._notify: Callable[[str, JsonObject], None] | None = None
        self.pid = 99
        self.requests: list[tuple[str, JsonObject | None]] = []

    def on_notification(self, callback: Callable[[str, JsonObject], None]) -> None:
        self._notify = callback

    def on_closed(self, callback: Callable[[str], None]) -> None:
        del callback

    async def start(self) -> None:
        return None

    async def close(self) -> None:
        return None

    async def notify(self, _method: str, _params: JsonObject | None = None) -> None:
        return None

    async def request(
        self, method: str, params: JsonObject | None = None, *, timeout: float | None = None
    ) -> JsonObject:
        del timeout
        self.requests.append((method, params))
        if method == "thread/read":
            return {"thread": {"id": "thread-attachments", "status": {"type": "idle"}}}
        if method == "turn/start":
            return {"turn": {"id": "turn-9", "status": "inProgress", "items": []}}
        return {}


def _turn_start_blocks(transport: _FakeCodexTransport, index: int) -> list[dict[str, object]]:
    _, params = [r for r in transport.requests if r[0] == "turn/start"][index]
    assert params is not None
    blocks = params["input"]
    assert isinstance(blocks, list)
    return cast(list[dict[str, object]], blocks)


async def test_codex_sender_delivers_inline_images_and_staged_file_notices(tmp_path: Path) -> None:
    png = _png_bytes()
    png_info = AttachmentInfo(id=uuid4(), name="pic.png", size=len(png), content_type="image/png")
    pdf_info = AttachmentInfo(id=uuid4(), name="doc.pdf", size=5, content_type="application/pdf")
    img_only = BridgeInboxItem(
        inbox_id=1,
        operation_id="op-codex-img-only",
        content="",
        delivery_mode=InboxDelivery.STEER,
        attachments=(png_info,),
    )
    combo = BridgeInboxItem(
        inbox_id=2,
        operation_id="op-codex-combo",
        content="Check doc",
        delivery_mode=InboxDelivery.STEER,
        attachments=(png_info, pdf_info),
    )
    blobs = {png_info.id: (png_info, png), pdf_info.id: (pdf_info, b"hello")}
    state_dir = tmp_path / "codex-state"
    state_dir.mkdir()
    reading = CodexReading("thread-attachments")
    transport = _FakeCodexTransport()
    session = DesktopSession(
        "thread-attachments", cast(DaemonAppServer, transport), asyncio.Event()
    )
    driver = CodexDriver(session, reading)

    host_one = _AttachmentHost([img_only], blobs)
    async with httpx.AsyncClient(transport=httpx.MockTransport(host_one.handle)) as http:
        sender = CodexSender(
            _client(_CODEX_BINDING, http), state_dir, reading, tuple, lambda _path, _wake: session
        )
        assert await sender._submit(driver, img_only) is True
    assert _turn_start_blocks(transport, 0) == [
        {"type": "image", "url": f"data:image/png;base64,{base64.b64encode(png).decode('ascii')}"}
    ]

    driver.status = "idle"
    host_two = _AttachmentHost([combo], blobs)
    async with httpx.AsyncClient(transport=httpx.MockTransport(host_two.handle)) as http:
        sender = CodexSender(
            _client(_CODEX_BINDING, http), state_dir, reading, tuple, lambda _path, _wake: session
        )
        assert await sender._submit(driver, combo) is True
    block_dicts = _turn_start_blocks(transport, 1)
    assert len(block_dicts) == 2
    assert block_dicts[0]["type"] == "text"
    first_text = str(block_dicts[0]["text"])
    assert "Check doc" in first_text and BRIDGE_ATTACHMENT_NOTICE_HEADER in first_text
    assert "doc.pdf" in first_text
    assert block_dicts[1]["type"] == "image"


@pytest.mark.parametrize("failure", _FAILURES)
async def test_codex_sender_sends_nothing_when_download_fails(tmp_path: Path, failure: int) -> None:
    pdf_info = AttachmentInfo(id=uuid4(), name="doc.pdf", size=5, content_type="application/pdf")
    fail_item = BridgeInboxItem(
        inbox_id=3,
        operation_id="op-codex-fail",
        content="",
        delivery_mode=InboxDelivery.STEER,
        attachments=(pdf_info,),
    )
    state_dir = tmp_path / "codex-fail-state"
    state_dir.mkdir()
    reading = CodexReading("thread-attachments")
    transport = _FakeCodexTransport()
    session = DesktopSession(
        "thread-attachments", cast(DaemonAppServer, transport), asyncio.Event()
    )
    driver = CodexDriver(session, reading)
    fail_host = _AttachmentHost([fail_item], {pdf_info.id: (pdf_info, b"hello")}, fail_read=failure)
    async with httpx.AsyncClient(transport=httpx.MockTransport(fail_host.handle)) as http:
        sender = CodexSender(
            _client(_CODEX_BINDING, http), state_dir, reading, tuple, lambda _path, _wake: session
        )
        assert await sender._submit(driver, fail_item) is False
    assert [method for method, _ in transport.requests if method == "turn/start"] == []
