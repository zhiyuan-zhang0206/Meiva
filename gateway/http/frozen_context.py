# meiva:link gateway/docs/entry-points.md

import argparse
import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import MappingProxyType
from typing import Annotated, Final, Literal, Protocol, Self
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import (
    UUID7,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    PositiveInt,
    TypeAdapter,
    model_validator,
)

from base.api_contracts.agent_contract import Harness
from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import (
    FrozenChatEvidenceError,
    FrozenChatStore,
    read_frozen_chat_child,
)
from gateway.schemas.stats import AgentCost, StatsWindowHours

MAX_CONTEXT_BLOB_BYTES: Final = 2 << 20
_MAX_DOCUMENT_BYTES: Final = 256 << 10
_MAX_INDEX_BYTES: Final = 1 << 20
_JSON_OBJECT = TypeAdapter(dict[str, object])
_CONTEXT_ROOT = "."
_NO_CACHE = {"Cache-Control": "no-store"}

type ContextKind = Literal["to-user", "ongoing", "inspector"]
type ContextDigest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
type ContextAlias = Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]


class _Wire(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid", hide_input_in_errors=True)


class _SignedIndex(_Wire):
    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


class _Reference(_Wire):
    agent: UUID7
    alias: ContextAlias
    owner: str
    kind: ContextKind
    sha256: ContextDigest


class _Index(_Wire):
    domain: Literal["meiva.frozen-chat-context.v1"]
    cluster: str
    archive_sha256: ContextDigest
    chat_manifest_sha256: ContextDigest
    authorized_at: AwareDatetime
    expires_at: AwareDatetime
    resources: tuple[_Reference, ...]


class _Document(_Wire):
    state: Literal["ready", "empty"]
    content: str | None
    modified_at: AwareDatetime | None
    version: ContextDigest | None

    @model_validator(mode="after")
    def review_document(self) -> Self:
        if (self.modified_at is None) != (self.version is None):
            raise ValueError("Frozen context file metadata is incomplete")
        if self.state == "empty":
            if self.content is not None:
                raise ValueError("An empty frozen context document has no body")
            return self
        if self.content is None or not self.content.strip() or self.version is None:
            raise ValueError("A ready frozen context document requires a source body")
        data = self.content.encode()
        if len(data) > _MAX_DOCUMENT_BYTES or body_digest(data) != self.version:
            raise ValueError("Frozen context document differs from its original bytes")
        return self


_FROZEN_ACTIVITY_WINDOWS = (
    None,
    StatsWindowHours.M5,
    StatsWindowHours.H1,
    StatsWindowHours.H24,
    StatsWindowHours.D7,
)


class _ActivityCost(AgentCost):
    model_config = ConfigDict(
        frozen=True, strict=True, extra="forbid", hide_input_in_errors=True, allow_inf_nan=False
    )

    @model_validator(mode="after")
    def require_all_ledger_fields(self) -> Self:
        if "incomplete_usage_reports" not in self.model_fields_set:
            raise ValueError("Frozen Activity requires the original incomplete usage count")
        return self


class _ActivityWindow(_Wire):
    agent_id: PositiveInt
    window_hours: int | None
    applied_window_hours: int | None
    cost: _ActivityCost


class _Activity(_Wire):
    as_of: AwareDatetime
    windows: tuple[_ActivityWindow, ...]

    @model_validator(mode="after")
    def require_all_windows(self) -> Self:
        if (
            tuple(window.window_hours for window in self.windows) != _FROZEN_ACTIVITY_WINDOWS
            or tuple(window.applied_window_hours for window in self.windows)
            != _FROZEN_ACTIVITY_WINDOWS
        ):
            raise ValueError("Frozen Activity requires the five approved windows in order")
        return self


class _Inspector(_Wire):
    state: Literal["ready"]
    alias: ContextAlias
    agent: UUID7
    owner: str
    manifest_sha256: ContextDigest
    harness: Harness
    label: str | None = None
    original_machine: str | None = None
    spawned_at: AwareDatetime | None = None
    llm_model: str | None = None
    reasoning_effort: str | None = None
    activity: _Activity | None = None


@dataclass(frozen=True, slots=True)
class FrozenContextKey:
    agent: UUID
    alias: str
    owner: str
    kind: ContextKind
    sha256: str


class FrozenContextRelay(Protocol):
    @property
    def node(self) -> str: ...

    async def fetch_context(self, key: FrozenContextKey) -> bytes: ...


@dataclass(frozen=True, slots=True)
class FrozenContextStore:
    directory: Path
    chat: FrozenChatStore
    index_sha256: str
    authorized_at: datetime
    expires_at: datetime
    clock: Callable[[], datetime]
    references: MappingProxyType[tuple[str, ContextKind], FrozenContextKey]

    @classmethod
    def load(
        cls,
        directory: Path,
        chat: FrozenChatStore,
        *,
        index_sha256: str,
        clock: Callable[[], datetime],
    ) -> Self:
        try:
            index = _load_context_index(directory, chat, index_sha256)
            return cls._from_index(directory, chat, index, index_sha256=index_sha256, clock=clock)
        except (KeyError, OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat context index is unavailable") from exc

    @classmethod
    def _from_index(
        cls,
        directory: Path,
        chat: FrozenChatStore,
        index: _Index,
        *,
        index_sha256: str,
        clock: Callable[[], datetime],
    ) -> Self:
        if (index.cluster, index.archive_sha256, index.chat_manifest_sha256) != (
            chat.manifest.cluster,
            chat.manifest.archive_sha256,
            chat.manifest_sha256,
        ):
            raise ValueError("Frozen context belongs to another Chat archive")
        references: dict[tuple[str, ContextKind], FrozenContextKey] = {}
        for ref in index.resources:
            agent = chat.agent_for_alias(ref.alias)
            pair = (ref.alias, ref.kind)
            if (ref.agent, ref.owner) != (agent.agent, agent.owner) or pair in references:
                raise ValueError("Frozen context resource differs from its original Agent or owner")
            references[pair] = FrozenContextKey(
                ref.agent, ref.alias, ref.owner, ref.kind, ref.sha256
            )
        store = cls(
            directory,
            chat,
            index_sha256,
            index.authorized_at,
            index.expires_at,
            clock,
            MappingProxyType(references),
        )
        store.require_current()
        return store

    def require_current(self) -> None:
        if not self.authorized_at <= self.clock() < self.expires_at:
            raise FrozenChatEvidenceError(
                "Frozen Chat context authorization is outside its validity"
            )

    def key(self, alias: str, kind: ContextKind) -> FrozenContextKey:
        _ = self.chat.agent_for_alias(alias)
        self.require_current()
        key = self.references.get((alias, kind))
        if key is None:
            raise FrozenChatEvidenceError("Frozen Chat context lacks an approved witness")
        return key

    def read(self, key: FrozenContextKey, *, owner: str) -> bytes:
        if key != self.key(key.alias, key.kind) or key.owner != owner:
            raise FrozenChatEvidenceError("Frozen Chat context is outside the original owner scope")
        try:
            raw = read_frozen_chat_child(
                self.directory,
                str(key.agent),
                f"{key.kind}.json",
                self.chat.euid,
                MAX_CONTEXT_BLOB_BYTES,
            )
            _ = self.decode(key, raw)
            return raw
        except (OSError, ValueError) as exc:
            raise FrozenChatEvidenceError("Frozen Chat context source is unavailable") from exc

    def decode(self, key: FrozenContextKey, raw: bytes) -> _Document | _Inspector:
        self.require_current()
        if len(raw) > MAX_CONTEXT_BLOB_BYTES or body_digest(raw) != key.sha256:
            raise FrozenChatEvidenceError("Frozen Chat context differs from its approved digest")
        if key.kind != "inspector":
            return _Document.model_validate_json(raw)
        facts = _Inspector.model_validate_json(raw)
        agent = self.chat.agent_for_alias(key.alias)
        if (facts.alias, facts.agent, facts.owner, facts.manifest_sha256, facts.harness) != (
            key.alias,
            key.agent,
            key.owner,
            self.chat.manifest_sha256,
            agent.harness,
        ):
            raise FrozenChatEvidenceError("Frozen Chat Inspector facts belong to another Agent")
        if ("label" in facts.model_fields_set and facts.label != agent.label) or (
            "original_machine" in facts.model_fields_set
            and facts.original_machine != agent.original_machine
        ):
            raise FrozenChatEvidenceError("Frozen Chat Inspector facts differ from its roster")
        if facts.activity is not None and (
            facts.activity.as_of != self.chat.manifest.snapshot_at
            or any(window.agent_id != int(key.alias) for window in facts.activity.windows)
        ):
            raise FrozenChatEvidenceError(
                "Frozen Chat Activity differs from the approved Agent or cut"
            )
        return facts


def _load_context_index(directory: Path, chat: FrozenChatStore, sha256: str) -> _Index:
    if not directory.is_absolute() or directory.resolve(strict=True) != directory:
        raise ValueError("Frozen context directory must be canonical")
    envelope = _SignedIndex.model_validate_json(
        read_frozen_chat_child(
            directory, _CONTEXT_ROOT, "manifest.json", chat.euid, _MAX_INDEX_BYTES
        )
    )
    wire = envelope.payload.encode()
    if (
        body_digest(wire) != sha256
        or not verify_ed25519(chat.operator_key, wire, bytes.fromhex(envelope.signature))
        or canonical_json(_JSON_OBJECT.validate_json(wire)) != wire
    ):
        raise ValueError("Frozen context differs from its signed approved index")
    return _Index.model_validate_json(wire)


def frozen_context_router(
    chat: FrozenChatStore,
    context: FrozenContextStore | None,
    authenticate: Callable[..., None],
    relay: FrozenContextRelay | None,
) -> APIRouter:
    router = APIRouter(prefix="/api/node/chat/agents", dependencies=[Depends(authenticate)])

    @router.get("/{alias}/context/{kind}")
    async def resource(alias: ContextAlias, kind: ContextKind, request: Request) -> Response:
        if request.query_params.multi_items() != [("manifest_sha256", chat.manifest_sha256)]:
            raise HTTPException(
                409, "Frozen Chat changed. Reload the Chat history.", headers=_NO_CACHE
            )
        try:
            _ = chat.agent_for_alias(alias)
            if context is None or relay is None:
                raise FrozenChatEvidenceError("Frozen Chat context is unconfigured")
            key = context.key(alias, kind)
            raw = (
                await asyncio.to_thread(context.read, key, owner=relay.node)
                if relay.node == key.owner
                else await relay.fetch_context(key)
            )
            document = context.decode(key, raw)
        except KeyError as exc:
            raise HTTPException(404, "Unknown frozen Chat Agent", headers=_NO_CACHE) from exc
        except (OSError, ValueError, TimeoutError) as exc:
            raise HTTPException(
                503, "Frozen Chat context is unavailable", headers=_NO_CACHE
            ) from exc
        return Response(
            document.model_dump_json(exclude_unset=True),
            media_type="application/json",
            headers=_NO_CACHE,
        )

    return router


class FrozenContextArguments(argparse.Namespace):
    frozen_chat_context_directory: Path | None
    frozen_chat_context_manifest_sha256: str | None


def frozen_context_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--frozen-chat-context-directory", type=Path)
    _ = parser.add_argument("--frozen-chat-context-manifest-sha256")


def load_frozen_context(
    args: FrozenContextArguments, chat: FrozenChatStore | None, *, clock: Callable[[], datetime]
) -> FrozenContextStore | None:
    directory, pin = args.frozen_chat_context_directory, args.frozen_chat_context_manifest_sha256
    if directory is None and pin is None:
        return None
    if directory is None or pin is None or chat is None:
        raise ValueError("Frozen context requires its directory, index pin and frozen Chat")
    return FrozenContextStore.load(directory, chat, index_sha256=pin, clock=clock)
