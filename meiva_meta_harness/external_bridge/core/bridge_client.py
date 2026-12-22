"""The Bridge's outbound HTTP to its Meiva Host."""

import base64
import contextlib
import hashlib
import os
import stat
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol
from urllib.parse import urlsplit
from uuid import UUID

import httpx

from base.api_contracts.external_bridge.wire import (
    BRIDGE_ACK,
    BRIDGE_ATTACHMENT_READ,
    BRIDGE_BINDINGS,
    BRIDGE_EVENTS,
    BRIDGE_HINTS,
    BRIDGE_PULL,
    MAX_BRIDGE_BATCH,
    AdmissionReceipt,
    BridgeAck,
    BridgeAckResult,
    BridgeAttachmentRead,
    BridgeAttachmentWindow,
    BridgeBinding,
    BridgeBindings,
    BridgeEvent,
    BridgeEvents,
    BridgeHint,
    BridgeInboxItem,
    BridgePage,
    BridgePull,
    BridgeWatermark,
)
from base.api_contracts.harness.values import AttachmentInfo
from base.host.boundary.untyped import object_of


@dataclass(frozen=True, slots=True)
class StagedAttachment:
    info: AttachmentInfo
    path: Path


def _safe_filename(raw: str) -> str:
    leaf = raw.replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join("_" if (ord(ch) < 32 or ord(ch) == 127) else ch for ch in leaf)
    if cleaned.strip(" .") == "":
        raise ValueError("Invalid attachment filename")
    return cleaned


def _ensure_private_dir(path: Path) -> None:
    if path.is_symlink():
        raise ValueError(f"Refusing symlinked attachment directory: {path}")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise ValueError(f"Attachment directory is not a regular directory: {path}")
    path.chmod(0o700)


def _matches_existing_file(path: Path, size: int, expected_sha256: str) -> bool:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return False
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Existing attachment path is not a regular file")
        if info.st_size != size:
            return False
        return hashlib.file_digest(stream, "sha256").hexdigest() == expected_sha256


class _Digest(Protocol):
    def update(self, data: bytes, /) -> None: ...
    def hexdigest(self) -> str: ...


@dataclass(slots=True)
class _AttachmentDownload:
    info: AttachmentInfo
    sha256: str
    final_path: Path
    temp_path: Path
    fd: int
    hasher: _Digest = field(default_factory=hashlib.sha256)
    received: int = 0

    def write_chunk(self, window: BridgeAttachmentWindow) -> int | None:
        current = AttachmentInfo(
            id=window.id,
            name=window.name,
            size=window.size,
            content_type=window.content_type,
        )
        if current != self.info or window.sha256 != self.sha256:
            raise ValueError("Bridge attachment metadata changed between chunks")
        chunk = base64.b64decode(window.data, validate=True)
        if not chunk or self.received + len(chunk) > self.info.size:
            raise ValueError("Invalid Bridge attachment chunk")
        view = memoryview(chunk)
        while view:
            written = os.write(self.fd, view)
            view = view[written:]
        self.hasher.update(chunk)
        self.received += len(chunk)
        if window.next_offset is None:
            if self.received != self.info.size:
                raise ValueError("Bridge attachment stream ended early")
            return None
        if window.next_offset != self.received or self.received >= self.info.size:
            raise ValueError("Bridge attachment next_offset is inconsistent")
        return window.next_offset

    def finalize(self) -> StagedAttachment:
        if self.hasher.hexdigest() != self.sha256:
            raise ValueError("Bridge attachment SHA-256 verification failed")
        os.fsync(self.fd)
        os.close(self.fd)
        self.fd = -1
        if self.final_path.is_symlink():
            raise ValueError("Refusing to replace a symlinked attachment path")
        _ = self.temp_path.replace(self.final_path)
        return StagedAttachment(info=self.info, path=self.final_path)

    def cleanup(self) -> None:
        if self.fd >= 0:
            os.close(self.fd)
            self.fd = -1
            with contextlib.suppress(OSError):
                self.temp_path.unlink(missing_ok=True)


def _private_temp(target_dir: Path) -> tuple[Path, int]:
    for slot in range(32):
        candidate = target_dir / f".meiva-bridge-{slot}"
        try:
            fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        except FileExistsError:
            continue
        return candidate, fd
    raise ValueError("No private assembly slot is available for this attachment")


def _open_download(target_dir: Path, window: BridgeAttachmentWindow) -> _AttachmentDownload | Path:
    info = AttachmentInfo(
        id=window.id, name=window.name, size=window.size, content_type=window.content_type
    )
    final_path = target_dir / _safe_filename(info.name)
    if final_path.parent != target_dir:
        raise ValueError("Invalid attachment destination path")
    if _matches_existing_file(final_path, info.size, window.sha256):
        return final_path
    temp_path, fd = _private_temp(target_dir)
    return _AttachmentDownload(
        info=info, sha256=window.sha256, final_path=final_path, temp_path=temp_path, fd=fd
    )


class EventConflictError(RuntimeError):
    def __init__(self, watermark: int) -> None:
        super().__init__(f"Bridge event sequence disagrees with Host watermark {watermark}")
        self.watermark = watermark


@dataclass(frozen=True, slots=True)
class BridgeHost:
    """One Meiva Host and this machine's token for it, read again on every request."""

    url: str
    token: Callable[[], str]
    http: httpx.AsyncClient

    def __post_init__(self) -> None:
        parsed = urlsplit(self.url)
        loopback = parsed.hostname in {"localhost", "127.0.0.1", "::1"}
        if (
            (parsed.scheme != "https" and not (parsed.scheme == "http" and loopback))
            or not parsed.hostname
            or parsed.username is not None
            or parsed.query
            or parsed.fragment
            or parsed.path.rstrip("/") != "/bridge/v1"
        ):
            raise ValueError("Bridge URL must be HTTPS (or loopback HTTP) at /bridge/v1")

    def endpoint(self, path: str) -> str:
        return self.url.rstrip("/").removesuffix("/bridge/v1") + path

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token()}", "Content-Type": "application/json"}

    async def bindings(self) -> list[BridgeBinding]:
        """The sessions this machine's agents have claimed."""
        response = await self.http.get(
            self.endpoint(BRIDGE_BINDINGS), headers=self.headers(), timeout=15
        )
        _ = response.raise_for_status()
        return BridgeBindings.model_validate_json(response.content).bindings


@dataclass(frozen=True, slots=True)
class BridgeClient:
    """One claimed session's scope on its Host."""

    host: BridgeHost
    binding: BridgeBinding

    def _scope(self) -> dict[str, object]:
        return self.binding.model_dump(include=set(BridgeBinding.model_fields))

    async def _post(self, path: str, body: BridgeBinding) -> httpx.Response:
        return await self.host.http.post(
            self.host.endpoint(path),
            headers=self.host.headers(),
            content=body.model_dump_json(),
            timeout=15,
        )

    async def pull(self, cursor: int, *, limit: int = MAX_BRIDGE_BATCH) -> BridgePage:
        query = BridgePull.model_validate({**self._scope(), "cursor": cursor, "limit": limit})
        response = await self._post(BRIDGE_PULL, query)
        _ = response.raise_for_status()
        return BridgePage.model_validate_json(response.content)

    async def ack(self, item: BridgeInboxItem, receipt: AdmissionReceipt) -> None:
        query = BridgeAck.model_validate(
            {
                **self._scope(),
                **item.model_dump(exclude={"content", "delivery_mode", "attachments"}),
                "receipt": receipt,
            }
        )
        response = await self._post(BRIDGE_ACK, query)
        _ = response.raise_for_status()
        _ = BridgeAckResult.model_validate_json(response.content)

    async def _fetch_attachment_window(
        self, inbox_id: int, attachment_id: UUID, offset: int
    ) -> BridgeAttachmentWindow:
        query = BridgeAttachmentRead.model_validate(
            {
                **self._scope(),
                "inbox_id": inbox_id,
                "attachment_id": attachment_id,
                "offset": offset,
            }
        )
        response = await self._post(BRIDGE_ATTACHMENT_READ, query)
        _ = response.raise_for_status()
        window = BridgeAttachmentWindow.model_validate_json(response.content)
        if window.id != attachment_id:
            raise ValueError("Bridge attachment response ID mismatch")
        return window

    async def read_attachment(
        self,
        inbox_id: int,
        attachment_id: UUID,
        *,
        uploads_dir: Path,
    ) -> StagedAttachment:
        _ensure_private_dir(uploads_dir)
        target_dir = uploads_dir / str(attachment_id)
        _ensure_private_dir(target_dir)
        window = await self._fetch_attachment_window(inbox_id, attachment_id, 0)
        opened = _open_download(target_dir, window)
        if isinstance(opened, Path):
            return StagedAttachment(
                info=AttachmentInfo(
                    id=window.id,
                    name=window.name,
                    size=window.size,
                    content_type=window.content_type,
                ),
                path=opened,
            )
        try:
            while (next_offset := opened.write_chunk(window)) is not None:
                window = await self._fetch_attachment_window(inbox_id, attachment_id, next_offset)
            return opened.finalize()
        finally:
            opened.cleanup()

    async def events(self, events: list[BridgeEvent]) -> int:
        query = BridgeEvents.model_validate({**self._scope(), "events": events})
        response = await self._post(BRIDGE_EVENTS, query)
        if response.status_code == 409:
            conflict = object_of(response.json)
            match conflict:
                case {"code": "event_gap" | "event_conflict", "watermark": int() as watermark}:
                    if events[0].seq != watermark + 1:
                        raise EventConflictError(watermark)
                case _:
                    pass
        _ = response.raise_for_status()
        return BridgeWatermark.model_validate_json(response.content).watermark

    async def hints(self) -> AsyncGenerator[BridgeHint]:
        query = {key: str(value) for key, value in self._scope().items()}
        async with self.host.http.stream(
            "GET",
            self.host.endpoint(BRIDGE_HINTS),
            params=query,
            headers={**self.host.headers(), "Accept": "text/event-stream"},
            timeout=35,
        ) as response:
            _ = response.raise_for_status()
            data: list[str] = []
            async for line in response.aiter_lines():
                if line.startswith("data:"):
                    data.append(line.removeprefix("data:").removeprefix(" "))
                elif not line and data:
                    hint = BridgeHint.model_validate_json("\n".join(data))
                    if (hint.binding_id, hint.generation) != (
                        self.binding.binding_id,
                        self.binding.generation,
                    ):
                        raise ValueError("Bridge stream changed binding scope")
                    data.clear()
                    yield hint
