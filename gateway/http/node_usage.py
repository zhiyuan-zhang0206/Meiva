# meiva:link gateway/docs/entry-points.md

import argparse
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    NonNegativeInt,
    TypeAdapter,
    model_validator,
)

from base.cluster.authority.peer_contract.ed25519 import verify_ed25519
from base.cluster.authority.peer_contract.trust import body_digest, canonical_json
from gateway.http.frozen_chat import FrozenChatStore, read_frozen_chat_child
from gateway.schemas.stats import StatsTokens, StatsWindowHours

_EXPIRY_CAP = datetime(2027, 3, 13, 10, tzinfo=UTC)
_MAX_MANIFEST_BYTES = 32 << 10
_NO_CACHE = {"Cache-Control": "no-store"}
_JSON_OBJECT = TypeAdapter(dict[str, object])

type _Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Wire(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False, hide_input_in_errors=True
    )


class _SignedUsage(_Wire):
    payload: str
    signature: Annotated[str, Field(pattern=r"^[0-9a-f]{128}$")]


class _UsageTokens(StatsTokens):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class _UsageWindow(_Wire):
    scope: Literal["frozen_usage"]
    as_of: AwareDatetime
    window_hours: StatsWindowHours
    applied_window_hours: int
    tokens: _UsageTokens
    cost_usd: NonNegativeFloat
    subscription_cost_usd: NonNegativeFloat
    usage_unpriced_calls: NonNegativeInt
    usage_incomplete_reports: NonNegativeInt
    openai_cost_usd: NonNegativeFloat | None
    anthropic_cost_usd: NonNegativeFloat | None
    google_cost_usd: NonNegativeFloat | None
    plugin_stats: None
    attention: None


class _UsageIndex(_Wire):
    domain: Literal["meiva.frozen-status-usage.v1"]
    cluster: Annotated[str, Field(min_length=1)]
    archive_sha256: _Digest
    snapshot_at: AwareDatetime
    expires_at: AwareDatetime
    legacy_cluster_label: Literal[".meiva"]
    windows: tuple[_UsageWindow, ...]

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if not self.snapshot_at < self.expires_at <= _EXPIRY_CAP:
            raise ValueError("Frozen usage has an invalid authorization window")
        if tuple(window.window_hours for window in self.windows) != tuple(StatsWindowHours):
            raise ValueError("Frozen usage requires the complete ordered set of historical windows")
        if any(
            window.as_of != self.snapshot_at or window.applied_window_hours != window.window_hours
            for window in self.windows
        ):
            raise ValueError("Frozen usage windows must share the approved snapshot and duration")
        return self


@dataclass(frozen=True, slots=True)
class FrozenUsageStore:
    chat: FrozenChatStore
    index: _UsageIndex
    manifest_sha256: str
    clock: Callable[[], datetime]

    @classmethod
    def load(
        cls,
        directory: Path,
        chat: FrozenChatStore,
        *,
        manifest_sha256: str,
        clock: Callable[[], datetime],
    ) -> Self:
        if not directory.is_absolute() or directory.resolve(strict=True) != directory:
            raise ValueError("Frozen usage directory must be canonical")
        envelope = _SignedUsage.model_validate_json(
            read_frozen_chat_child(directory, ".", "manifest.json", chat.euid, _MAX_MANIFEST_BYTES)
        )
        wire = envelope.payload.encode()
        if (
            body_digest(wire) != manifest_sha256
            or not verify_ed25519(chat.operator_key, wire, bytes.fromhex(envelope.signature))
            or canonical_json(_JSON_OBJECT.validate_json(wire)) != wire
        ):
            raise ValueError("Frozen usage differs from the signed approved snapshot")
        index = _UsageIndex.model_validate_json(wire)
        if (index.cluster, index.archive_sha256, index.snapshot_at) != (
            chat.manifest.cluster,
            chat.manifest.archive_sha256,
            chat.manifest.snapshot_at,
        ):
            raise ValueError("Frozen usage does not match the configured cluster and cut")
        return cls(chat=chat, index=index, manifest_sha256=manifest_sha256, clock=clock)


def frozen_usage_router(store: FrozenUsageStore, authenticate: Callable[..., None]) -> APIRouter:
    router = APIRouter(prefix="/api/node/status", dependencies=[Depends(authenticate)])

    @router.get("/usage")
    async def usage(
        request: Request, hours: StatsWindowHours = StatsWindowHours.H24
    ) -> JSONResponse:
        query = request.query_params
        if set(query) - {"hours", "manifest_sha256"} or len(query.getlist("hours")) > 1:
            raise HTTPException(422, "Invalid frozen usage query", headers=_NO_CACHE)
        pins = query.getlist("manifest_sha256")
        if pins and pins != [store.manifest_sha256]:
            raise HTTPException(409, "Frozen usage changed. Reload Status.", headers=_NO_CACHE)
        if not store.index.snapshot_at <= store.clock() < store.index.expires_at:
            raise HTTPException(503, "Frozen usage is unavailable", headers=_NO_CACHE)
        window = next(window for window in store.index.windows if window.window_hours == hours)
        payload = window.model_dump(mode="json")
        payload["manifest_sha256"] = store.manifest_sha256
        return JSONResponse(payload, headers=_NO_CACHE)

    return router


class FrozenUsageArguments(argparse.Namespace):
    frozen_status_usage_directory: Path | None
    frozen_status_usage_manifest_sha256: str | None


def frozen_usage_arguments(parser: argparse.ArgumentParser) -> None:
    _ = parser.add_argument("--frozen-status-usage-directory", type=Path)
    _ = parser.add_argument("--frozen-status-usage-manifest-sha256")


def load_frozen_usage(
    args: FrozenUsageArguments, chat: FrozenChatStore | None, *, clock: Callable[[], datetime]
) -> FrozenUsageStore | None:
    directory, pin = args.frozen_status_usage_directory, args.frozen_status_usage_manifest_sha256
    if directory is None and pin is None:
        return None
    if directory is None or pin is None or chat is None:
        raise ValueError(
            "Frozen usage requires its directory, manifest pin and trusted frozen Chat"
        )
    return FrozenUsageStore.load(directory, chat, manifest_sha256=pin, clock=clock)
