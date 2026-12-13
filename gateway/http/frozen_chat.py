# meiva:link gateway/docs/entry-points.md

import argparse
import asyncio
import os
import re
import stat
from bisect import bisect_right
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from itertools import accumulate
from pathlib import Path
from typing import Annotated, Final, Literal, Protocol, Self
from uuid import UUID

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
MAX_FROZEN_CHAT_PAGE_BYTES: Final = 8 << 20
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


class _VersionedDirectory(_Directory):
    manifest_sha256: _Digest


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


@dataclass(frozen=True, slots=True)
class FrozenChatPageKey:
    agent: UUID
    alias: str
    owner: str
    index: int
    sha256: str
    count: int


class FrozenChatRelay(Protocol):
    @property
    def node(self) -> str: ...

    async def fetch(self, page: FrozenChatPageKey) -> bytes: ...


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


def read_frozen_chat_file(parent: int | None, name: Path | str, euid: int, maximum: int) -> bytes:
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


def read_frozen_chat_child(
    directory: Path, child: str, filename: str, euid: int, maximum: int
) -> bytes:
    with _directory(directory, euid) as root, _directory(child, euid, parent=root) as parent:
        return read_frozen_chat_file(parent, filename, euid, maximum)


@dataclass(frozen=True, slots=True)
class FrozenChatStore:
    directory: Path
    euid: int
    manifest: _Manifest
    manifest_sha256: str
    operator_key: bytes
    legacy_v2: bool = False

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
        legacy_v2_manifest_sha256: str | None = None,
    ) -> Self:
        if legacy_v2_manifest_sha256 is not None and legacy_v2_manifest_sha256 != manifest_sha256:
            raise FrozenChatEvidenceError(
                "Legacy v2 compatibility requires its approved manifest pin"
            )
        try:
            with _directory(directory, euid) as root:
                envelope = _SignedManifest.model_validate_json(
                    read_frozen_chat_file(root, "manifest.json", euid, _MAX_MANIFEST_BYTES)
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
        return cls(
            directory,
            euid,
            manifest,
            manifest_sha256,
            operator_key,
            legacy_v2=legacy_v2_manifest_sha256 is not None,
        )

    def roster(self) -> _Directory:
        if self.legacy_v2:
            return _Directory(agents=self.manifest.agents, snapshot_at=self.manifest.snapshot_at)
        return _VersionedDirectory(
            agents=self.manifest.agents,
            snapshot_at=self.manifest.snapshot_at,
            manifest_sha256=self.manifest_sha256,
        )

    def accepts_manifest(self, manifest_sha256: str | None) -> bool:
        if manifest_sha256 is None:
            return self.legacy_v2
        return manifest_sha256 == self.manifest_sha256

    def agent_for_alias(self, alias: str) -> _Agent:
        agent = next((row for row in self.manifest.agents if row.alias == alias), None)
        if agent is None:
            raise KeyError(alias)
        return agent

    @property
    def owners(self) -> frozenset[str]:
        return frozenset(agent.owner for agent in self.manifest.agents)

    def page_key(self, alias: str, index: int) -> FrozenChatPageKey:
        agent = self.agent_for_alias(alias)
        if not 0 <= index < len(agent.pages):
            raise FrozenChatEvidenceError("Unknown frozen Chat page")
        ref = agent.pages[index]
        return FrozenChatPageKey(
            agent.agent, agent.alias, agent.owner, index, ref.sha256, ref.count
        )

    def _timeline_window(self, alias: str, cursor: int, order: _Order) -> _Window | None:
        agent = self.agent_for_alias(alias)
        boundaries = tuple(accumulate((ref.count for ref in agent.pages), initial=0))
        return _window(boundaries, cursor, order)

    def _timeline(self, key: FrozenChatPageKey, window: _Window, raw: bytes) -> _Timeline:
        page = self._decode_page(key, raw)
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

    def read_page(self, key: FrozenChatPageKey) -> bytes:
        try:
            if self.page_key(key.alias, key.index) != key:
                raise FrozenChatEvidenceError("Frozen Chat page key differs from the manifest")
            raw = read_frozen_chat_child(
                self.directory,
                str(key.agent),
                f"page-{key.index:05d}.json",
                self.euid,
                MAX_FROZEN_CHAT_PAGE_BYTES,
            )
            if body_digest(raw) != key.sha256:
                raise FrozenChatEvidenceError("Frozen Chat page digest differs from the manifest")
            return raw
        except (OSError, KeyError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat page is unavailable") from exc

    def _decode_page(self, key: FrozenChatPageKey, raw: bytes) -> tuple[_Entry, ...]:
        try:
            if len(raw) > MAX_FROZEN_CHAT_PAGE_BYTES or body_digest(raw) != key.sha256:
                raise FrozenChatEvidenceError("Frozen Chat page digest differs from the manifest")
            page = _Page.model_validate_json(raw)
            if (page.agent, page.archive_sha256, len(page.entries)) != (
                key.agent,
                self.manifest.archive_sha256,
                key.count,
            ):
                raise FrozenChatEvidenceError("Frozen Chat page is outside its approved scope")
            return page.entries
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat page is unavailable") from exc


def frozen_chat_router(
    store: FrozenChatStore, authenticate: Callable[..., None], relay: FrozenChatRelay | None = None
) -> APIRouter:
    router = APIRouter(prefix="/api/node/chat/agents", dependencies=[Depends(authenticate)])

    @router.get("")
    def roster() -> Response:
        return _response(store.roster())

    @router.get("/{alias}/timeline")
    async def timeline(
        alias: _Decimal,
        after_id: _Cursor = "0",
        order: _Order = "asc",
        manifest_sha256: str | None = None,
    ) -> Response:
        if not store.accepts_manifest(manifest_sha256):
            raise HTTPException(
                409,
                "Frozen Chat changed. Reload the Chat history.",
                headers={"Cache-Control": "no-store"},
            )
        try:
            window = store._timeline_window(alias, int(after_id), order)
            if window is None:
                return _response(_Timeline())
            key = store.page_key(alias, window.page)
            raw = (
                await relay.fetch(key)
                if relay is not None and relay.node != key.owner
                else await asyncio.to_thread(store.read_page, key)
            )
            timeline = await asyncio.to_thread(store._timeline, key, window, raw)
            return _response(timeline)
        except KeyError as exc:
            raise HTTPException(404, "Unknown frozen Chat Agent") from exc
        except FrozenChatEvidenceError as exc:
            raise HTTPException(503, "Frozen Chat history is unavailable") from exc

    return router


def _response(data: BaseModel) -> Response:
    return Response(
        data.model_dump_json(), media_type="application/json", headers={"Cache-Control": "no-store"}
    )


class FrozenChatArguments(argparse.Namespace):
    frozen_chat_directory: Path | None
    frozen_chat_operator_key: str | None
    frozen_chat_cluster: str | None
    frozen_chat_archive_sha256: str | None
    frozen_chat_manifest_sha256: str | None
    frozen_chat_legacy_v2_manifest_sha256: str | None


def frozen_chat_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--frozen-chat-directory", type=Path)
    _ = parser.add_argument("--frozen-chat-operator-key")
    _ = parser.add_argument("--frozen-chat-cluster")
    _ = parser.add_argument("--frozen-chat-archive-sha256")
    _ = parser.add_argument("--frozen-chat-manifest-sha256")
    _ = parser.add_argument("--frozen-chat-legacy-v2-manifest-sha256")


def load_frozen_chat(args: FrozenChatArguments, *, euid: int) -> FrozenChatStore | None:
    directory, public_key, cluster, archive, manifest = (
        args.frozen_chat_directory,
        args.frozen_chat_operator_key,
        args.frozen_chat_cluster,
        args.frozen_chat_archive_sha256,
        args.frozen_chat_manifest_sha256,
    )
    if all(
        value is None
        for value in (
            directory,
            public_key,
            cluster,
            archive,
            manifest,
            args.frozen_chat_legacy_v2_manifest_sha256,
        )
    ):
        return None
    if (
        directory is None
        or not directory.is_absolute()
        or not cluster
        or public_key is None
        or archive is None
        or manifest is None
        or re.fullmatch(r"[0-9a-f]{64}", public_key) is None
        or re.fullmatch(r"[0-9a-f]{64}", archive) is None
        or re.fullmatch(r"[0-9a-f]{64}", manifest) is None
    ):
        raise ValueError(
            "Frozen Chat requires a private absolute directory, public key, cluster and both digests"
        )
    return FrozenChatStore.load(
        directory,
        operator_key=bytes.fromhex(public_key),
        cluster=cluster,
        archive_sha256=archive,
        manifest_sha256=manifest,
        euid=euid,
        legacy_v2_manifest_sha256=args.frozen_chat_legacy_v2_manifest_sha256,
    )
