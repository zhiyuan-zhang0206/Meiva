from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterable

from pydantic import BaseModel, ConfigDict, ValidationError
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import NoPermissionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from base.api_contracts.runtime_event import ActiveDraftBlock, Epoch, OpaqueId, TimelineDraftKind
from base.events.live.bus import EventBus

_log = logging.getLogger(__name__)

LIVE_DRAFTS_KEY_PREFIX = "meiva:runtime_drafts:"
LIVE_DRAFTS_TTL_S = 86400
LIVE_DRAFTS_WRITE_TIMEOUT_S = 1.0
LIVE_DRAFTS_READ_TIMEOUT_S = 0.5
MAX_SNAPSHOT_BLOCKS = 256
MAX_SNAPSHOT_TEXT_CHARS = 32768
MAX_SNAPSHOT_TOTAL_CHARS = 256 * 1024
PRIORITY_DRAFT_KINDS: frozenset[TimelineDraftKind] = frozenset({"input", "reply"})


def select_eviction_key[K](
    entries: Iterable[tuple[K, TimelineDraftKind, bool]],
    incoming: TimelineDraftKind,
) -> K | None:
    items = list(entries)
    for key, kind, done in items:
        if kind not in PRIORITY_DRAFT_KINDS and done:
            return key
    for key, kind, _ in items:
        if kind not in PRIORITY_DRAFT_KINDS:
            return key
    if incoming in PRIORITY_DRAFT_KINDS:
        for key, _, done in items:
            if done:
                return key
        return items[0][0] if items else None
    return None


class RuntimeDraftSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    epoch: Epoch
    context_id: OpaqueId
    turn_id: OpaqueId
    blocks: tuple[ActiveDraftBlock, ...] = ()


def live_drafts_key(agent_id: int) -> str:
    return f"{LIVE_DRAFTS_KEY_PREFIX}{agent_id}"


def bound_snapshot(snapshot: RuntimeDraftSnapshot) -> RuntimeDraftSnapshot:
    indexed = list(enumerate(snapshot.blocks))
    selected: dict[int, ActiveDraftBlock] = {}
    remaining = MAX_SNAPSHOT_TOTAL_CHARS

    def _keep(idx: int, block: ActiveDraftBlock) -> None:
        nonlocal remaining
        if len(selected) >= MAX_SNAPSHOT_BLOCKS:
            return
        if block.text and remaining <= 0:
            return
        limit = min(MAX_SNAPSHOT_TEXT_CHARS, remaining)
        text = block.text if len(block.text) <= limit else block.text[:limit]
        remaining -= len(text)
        selected[idx] = block if text == block.text else block.model_copy(update={"text": text})

    for idx, block in reversed(indexed):
        if block.kind in PRIORITY_DRAFT_KINDS:
            _keep(idx, block)
    for idx, block in reversed(indexed):
        if idx not in selected:
            _keep(idx, block)
    bounded = tuple(selected[idx] for idx in sorted(selected))
    return snapshot.model_copy(update={"blocks": bounded})


async def write_live_drafts(
    bus: EventBus,
    agent_id: int,
    snapshot: RuntimeDraftSnapshot,
    *,
    ttl_s: int = LIVE_DRAFTS_TTL_S,
    timeout_s: float = LIVE_DRAFTS_WRITE_TIMEOUT_S,
) -> bool:
    payload = bound_snapshot(snapshot).model_dump_json()
    key = live_drafts_key(agent_id)
    try:
        async with asyncio.timeout(timeout_s):
            _ = await bus.async_redis().set(key, payload, ex=ttl_s)
    except (TimeoutError, RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.debug("live draft snapshot write for agent %s skipped", agent_id, exc_info=True)
        return False
    return True


async def clear_live_drafts(
    bus: EventBus,
    agent_id: int,
    *,
    timeout_s: float = LIVE_DRAFTS_WRITE_TIMEOUT_S,
) -> bool:
    key = live_drafts_key(agent_id)
    try:
        async with asyncio.timeout(timeout_s):
            _ = await bus.async_redis().delete(key)
    except (TimeoutError, RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.debug("live draft snapshot clear for agent %s skipped", agent_id, exc_info=True)
        return False
    return True


async def read_live_drafts(
    bus: EventBus,
    agent_id: int,
    *,
    timeout_s: float = LIVE_DRAFTS_READ_TIMEOUT_S,
) -> RuntimeDraftSnapshot | None:
    key = live_drafts_key(agent_id)
    try:
        async with asyncio.timeout(timeout_s):
            raw = await bus.async_redis().get(key)
    except (TimeoutError, RedisConnectionError, RedisTimeoutError, NoPermissionError, OSError):
        _log.debug("live draft snapshot read for agent %s skipped", agent_id, exc_info=True)
        return None
    if raw is None:
        return None
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return None
    elif isinstance(raw, str):
        text = raw
    else:
        return None
    try:
        return RuntimeDraftSnapshot.model_validate_json(text)
    except ValidationError:
        return None
