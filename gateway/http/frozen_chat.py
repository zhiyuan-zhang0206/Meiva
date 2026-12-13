# meiva:link gateway/docs/entry-points.md

import os
import stat
from bisect import bisect_right
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import (
    UUID7,
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.agent_contract import Harness
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json

_MAX_MANIFEST_BYTES = 1 << 20
_MAX_PAGE_BYTES = 8 << 20
_MAX_PAGE_ROWS = 128
_JSON_OBJECT = TypeAdapter(dict[str, object])


def _positive_id(value: str) -> str:
    if int(value) > MAX_SEQ:
        raise ValueError("Decimal identifier is out of range")
    return value


type _Decimal = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$"), AfterValidator(_positive_id)]
type _Cursor = Annotated[
    str, Field(pattern=r"^(0|[1-9][0-9]{0,18})$"), AfterValidator(_positive_id)
]
type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type _Order = Literal["asc", "desc"]


class FrozenChatEvidenceError(ValueError): ...


class _Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class _SignedManifest(_Wire):
    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


class _PageRef(_Wire):
    sha256: _Digest
    count: Annotated[int, Field(ge=1, le=_MAX_PAGE_ROWS)]


class _DirectoryRow(_Wire):
    agent: UUID7
    alias: _Decimal
    owner: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}$")]
    harness: Harness
    label: str | None
    parent_alias: _Decimal | None
    original_machine: str | None


class _Agent(_DirectoryRow):
    pages: Annotated[tuple[_PageRef, ...], Field(min_length=1)]


class _Manifest(_Wire):
    domain: Literal["meiva.frozen-chat-read-model.v1"]
    cluster: Annotated[str, Field(min_length=1)]
    archive_sha256: _Digest
    snapshot_at: AwareDatetime
    agents: Annotated[tuple[_Agent, ...], Field(min_length=1)]

    @model_validator(mode="after")
    def unique_agents(self) -> Self:
        if len({row.alias for row in self.agents}) != len(self.agents) or len(
            {row.agent for row in self.agents}
        ) != len(self.agents):
            raise ValueError("Frozen Chat manifest repeats an Agent identity")
        return self


class _Entry(_Wire):
    kind: Literal["input", "reply"]
    legacy_id: _Decimal
    created_at: AwareDatetime
    content: str | None
    reply_unavailable: bool
    attachment_unavailable: bool
    seen: bool | None

    @model_validator(mode="after")
    def validate_read_state(self) -> Self:
        if (self.kind == "input") != (self.seen is None):
            raise ValueError("Only a publication carries an original seen status")
        if (self.content is None) != self.reply_unavailable:
            raise ValueError("Frozen Chat rows must identify unavailable content")
        return self


class _Page(_Wire):
    domain: Literal["meiva.frozen-chat-page.v1"]
    archive_sha256: _Digest
    agent: UUID7
    entries: Annotated[tuple[_Entry, ...], Field(min_length=1, max_length=_MAX_PAGE_ROWS)]


class _Directory(_Wire):
    agents: tuple[_DirectoryRow, ...]
    snapshot_at: AwareDatetime


class _TimelineEntry(_Entry):
    id: _Decimal


class _Timeline(_Wire):
    entries: tuple[_TimelineEntry, ...] = ()
    next_after_id: _Decimal | None = None


@dataclass(frozen=True, slots=True)
class _Window:
    page: int
    rows: range
    offset: int
    has_more: bool


def _window(boundaries: tuple[int, ...], cursor: int, order: _Order) -> _Window | None:
    total = boundaries[-1]
    if order == "desc":
        stop = min(cursor - 1, total) if cursor else total
        if stop <= 0:
            return None
        index = bisect_right(boundaries, stop - 1) - 1
        return _Window(
            index, range(stop - 1 - boundaries[index], -1, -1), boundaries[index], index > 0
        )
    if cursor >= total:
        return None
    index = bisect_right(boundaries, cursor) - 1
    return _Window(
        index,
        range(cursor - boundaries[index], boundaries[index + 1] - boundaries[index]),
        boundaries[index],
        boundaries[index + 1] < total,
    )


@contextmanager
def _directory(path: Path | str, euid: int, *, parent: int | None = None) -> Generator[int]:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        info = os.fstat(fd)
        if info.st_uid != euid or stat.S_IMODE(info.st_mode) != 0o700:
            raise FrozenChatEvidenceError("Frozen Chat storage directory must be owner-only")
        yield fd
    finally:
        os.close(fd)


def _read(parent: int, name: str, euid: int, maximum: int) -> bytes:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != euid
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size > maximum
        ):
            raise FrozenChatEvidenceError("Frozen Chat evidence must be a bounded owner-only file")
        data = file.read(maximum + 1)
        if len(data) > maximum:
            raise FrozenChatEvidenceError("Frozen Chat evidence exceeds its size limit")
        return data


@dataclass(frozen=True, slots=True)
class FrozenChatStore:
    directory: Path
    euid: int
    manifest: _Manifest

    @classmethod
    def load(
        cls,
        directory: Path,
        *,
        operator_key: bytes,
        cluster: str,
        archive_sha256: str,
        manifest_sha256: str,
        euid: int,
    ) -> Self:
        try:
            with _directory(directory, euid) as root:
                envelope = _SignedManifest.model_validate_json(
                    _read(root, "manifest.json", euid, _MAX_MANIFEST_BYTES)
                )
            payload = envelope.payload.encode("utf-8")
            if body_digest(payload) != manifest_sha256:
                raise FrozenChatEvidenceError(
                    "Frozen Chat manifest differs from the reviewed payload"
                )
            if not verify_ed25519(operator_key, payload, bytes.fromhex(envelope.signature)):
                raise FrozenChatEvidenceError("Frozen Chat manifest signature is invalid")
            manifest = _Manifest.model_validate_json(payload)
            if payload != canonical_json(_JSON_OBJECT.validate_json(payload)) or (
                manifest.cluster,
                manifest.archive_sha256,
            ) != (cluster, archive_sha256):
                raise FrozenChatEvidenceError(
                    "Frozen Chat manifest does not match the approved cut"
                )
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat manifest is unavailable") from exc
        return cls(directory, euid, manifest)

    def roster(self) -> _Directory:
        return _Directory(agents=self.manifest.agents, snapshot_at=self.manifest.snapshot_at)

    def timeline(self, alias: str, *, cursor: int, order: _Order) -> _Timeline:
        agent = next((row for row in self.manifest.agents if row.alias == alias), None)
        if agent is None:
            raise KeyError(alias)
        boundaries = tuple(accumulate((ref.count for ref in agent.pages), initial=0))
        window = _window(boundaries, cursor, order)
        if window is None:
            return _Timeline()
        page = self._page(agent, window.page)
        entries: list[_TimelineEntry] = []
        for position in window.rows:
            entry = page[position]
            entries.append(
                _TimelineEntry(
                    id=str(position + window.offset + 1),
                    kind=entry.kind,
                    legacy_id=entry.legacy_id,
                    created_at=entry.created_at,
                    content=entry.content,
                    reply_unavailable=entry.reply_unavailable,
                    attachment_unavailable=entry.attachment_unavailable,
                    seen=entry.seen,
                )
            )
        next_id = entries[-1].id if window.has_more else None
        return _Timeline(entries=tuple(entries), next_after_id=next_id)

    def _page(self, agent: _Agent, index: int) -> tuple[_Entry, ...]:
        expected = agent.pages[index]
        try:
            with (
                _directory(self.directory, self.euid) as root,
                _directory(str(agent.agent), self.euid, parent=root) as pages,
            ):
                raw = _read(pages, f"page-{index:05d}.json", self.euid, _MAX_PAGE_BYTES)
            if body_digest(raw) != expected.sha256:
                raise FrozenChatEvidenceError("Frozen Chat page digest differs from the manifest")
            page = _Page.model_validate_json(raw)
            if (page.agent, page.archive_sha256, len(page.entries)) != (
                agent.agent,
                self.manifest.archive_sha256,
                expected.count,
            ):
                raise FrozenChatEvidenceError("Frozen Chat page is outside its approved scope")
            return page.entries
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat page is unavailable") from exc


def frozen_chat_router(store: FrozenChatStore, authenticate: Callable[..., None]) -> APIRouter:
    router = APIRouter(prefix="/api/node/chat/agents", dependencies=[Depends(authenticate)])

    @router.get("")
    def roster() -> Response:
        return _response(store.roster())

    @router.get("/{alias}/timeline")
    def timeline(alias: _Decimal, after_id: _Cursor = "0", order: _Order = "asc") -> Response:
        try:
            return _response(store.timeline(alias, cursor=int(after_id), order=order))
        except KeyError as exc:
            raise HTTPException(404, "Unknown frozen Chat Agent") from exc
        except FrozenChatEvidenceError as exc:
            raise HTTPException(503, "Frozen Chat history is unavailable") from exc

    return router


def _response(data: BaseModel) -> Response:
    return Response(
        data.model_dump_json(), media_type="application/json", headers={"Cache-Control": "no-store"}
    )
