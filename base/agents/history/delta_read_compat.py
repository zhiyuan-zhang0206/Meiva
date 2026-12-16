"""Delta read compatibility — reconstruct delta-written messages for plain readers.

Transition layer for the checkpoint write-model cutover (tasks #3180/#3181).
Once the `messages` channel is a LangGraph `DeltaChannel`, a stored checkpoint
usually carries no materialized `messages` value — the value lives as
per-superstep writes and is rebuilt by replaying the ancestor chain. Delta-aware
code replays on read; every other reader (vanilla-era agent code, the gateway
timeline readers, fork and impersonation copies) would instead see an empty
list, silently. This module detects a delta-written checkpoint, folds its write
chain through the message reducer, and injects the resulting plain list into
`channel_values` for those readers.

Reads only: nothing here writes to the store, and the layer is inert on
vanilla-written threads (their `messages` value is present, so nothing runs).
Like the guard shim before it, this is a deliberately removable transition
layer: delete it after the cutover has been stable for the agreed window.

Detection is narrow on purpose. A checkpoint is delta-shaped when either

* its `messages` value is absent (``MISSING``) while its metadata carries the
  delta replay counters (`counters_since_delta_snapshot`), or
* its `messages` value is a stored `_DeltaSnapshot` (a delta snapshot step).

Absence alone is NOT delta evidence — a fresh thread's first checkpoint
legitimately has no messages value — so it must never be the key.

Failure policy: reconstruction errors propagate to the caller. A reader that
kept going with an empty history could compact or rewrite over real data;
failing loudly keeps the data and makes the fault visible.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import (
    AsyncGenerator,
    AsyncIterator,
    Awaitable,
    Callable,
    Generator,
    Iterator,
    Mapping,
    Sequence,
)
from contextlib import contextmanager
from copy import copy, deepcopy
from dataclasses import dataclass, field
from typing import Literal, Protocol

from langchain_core.messages import (
    BaseMessage,
    MessageLikeRepresentation,
    RemoveMessage,
    convert_to_messages,
)
from langchain_core.messages.utils import message_chunk_to_message
from langchain_core.runnables import RunnableConfig
from langgraph._internal._typing import MISSING
from langgraph.channels.delta import DeltaChannel
from langgraph.checkpoint.base import (
    BaseCheckpointSaver,
    ChannelVersions,
    Checkpoint,
    CheckpointMetadata,
    CheckpointTuple,
    DeltaChannelHistory,
)
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.errors import EmptyChannelError
from langgraph.graph.message import add_messages

from base.agents.messages.identity import (
    held_value,
    message_group,
    normalize_checkpoint_message_ids,
    normalize_message_group,
    normalize_stored_message_ids,
)
from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_mapping, object_of
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation

CHECKPOINT_INCARNATION = "__meiva_runtime_incarnation"


def checkpoint_incarnation(config: RunnableConfig) -> RuntimeIncarnation | None:
    value = object_of(config.get("configurable", {}).get, CHECKPOINT_INCARNATION)
    if value is None or isinstance(value, RuntimeIncarnation):
        return value
    raise TypeError("Invalid checkpoint writer identity")


def bind_checkpoint_incarnation(
    config: RunnableConfig, incarnation: RuntimeIncarnation | None
) -> RunnableConfig:
    if incarnation is None:
        return config
    return {
        **config,
        "configurable": {**config.get("configurable", {}), CHECKPOINT_INCARNATION: incarnation},
    }


DELTA_COUNTERS_KEY = "counters_since_delta_snapshot"
"""Checkpoint-metadata key carrying per-channel delta replay counters.

Written by delta-capable runtimes for every checkpoint they create, except at
a snapshot step (where the counters reset to zero and the materialized
`_DeltaSnapshot` value speaks for itself). Its presence is the primary
delta-written marker.
"""


@dataclass
class ReadSpan:
    """Timing and outcome of one explicit checkpoint read operation."""

    started_at: float = field(default_factory=time.monotonic)
    phase: str = "tuple_read"
    tuple_read_ms: float = 0.0
    history_read_ms: float = 0.0
    fold_ms: float = 0.0


# meiva:note
# Call the saver's `aget_tuple` as the read wrapper installed on it (`wrap_saver_reads_with_delta_reconstruction`)
# answers it: that wrapper takes the recovery scope as a keyword the original method does not declare.
async def _read_with_scope(
    reader: Callable[..., Awaitable[CheckpointTuple | None]],
    config: RunnableConfig,
    scope: RecoveryReconstructionScope,
) -> CheckpointTuple | None:
    return await reader(config, reconstruction=scope)


@dataclass(eq=False)
class RecoveryReconstructionScope:
    """One turn/recovery's message-list cache entry, never a graph state snapshot."""

    saver: BaseCheckpointSaver[str]
    thread_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    generation: int = 0
    key: tuple[str, str, str] | None = None
    messages: list[BaseMessage] | None = None
    last_checkpoint_id: str | None = None
    active: bool = True

    def reader(self) -> BaseCheckpointSaver[str]:
        """Bind this scope to a read view while retaining the original write owner.

        Copy the saver's instance fields, never its pool, serializer or write
        buffers. Installed write/flush closures still target the original saver.
        The read wrapper receives the scope directly, even from LangGraph tasks.
        """
        if not self.active:
            raise RuntimeError("checkpoint recovery scope has ended")
        view = copy(self.saver)

        async def aget_tuple(config: RunnableConfig) -> CheckpointTuple | None:
            return await _read_with_scope(self.saver.aget_tuple, config, self)

        def get_tuple(config: RunnableConfig) -> CheckpointTuple | None:
            return type(self.saver).get_tuple(view, config)

        view.aget_tuple = aget_tuple
        view.get_tuple = get_tuple
        return view

    def invalidate(self) -> None:
        self.generation += 1
        self.key = None
        self.messages = None

    def seed(self, checkpoint_id: str, messages: object, *, checkpoint_ns: str = "") -> None:
        if not self.active or not is_object_list(messages):
            return
        typed: list[BaseMessage] = []
        for item in messages:
            if not isinstance(item, BaseMessage):
                return
            typed.append(item)
        copied = deepcopy(typed)
        _ = normalize_stored_message_ids(copied)
        self.key = (self.thread_id, checkpoint_id, checkpoint_ns)
        self.messages = copied


# meiva:note
# Seed the active recovery scope with the in-memory messages of a known checkpoint id.
def seed_checkpoint_messages(
    scope: object,
    checkpoint_id: str,
    messages: object,
) -> None:
    if isinstance(scope, RecoveryReconstructionScope):
        scope.seed(checkpoint_id, messages)


# meiva:note
# Read back the latest reconstructed (checkpoint_id, messages) pair held by an active recovery scope.
def retained_reconstruction(
    scope: object,
) -> tuple[str, list[BaseMessage]] | None:
    if (
        isinstance(scope, RecoveryReconstructionScope)
        and scope.key is not None
        and scope.messages is not None
    ):
        return (scope.key[1], scope.messages)
    return None


# meiva:note
# Seed the active recovery scope with the in-memory messages of the just-flushed checkpoint.
def seed_latest_checkpoint_messages(
    scope: object,
    messages: object,
) -> None:
    if not isinstance(scope, RecoveryReconstructionScope):
        return
    if not isinstance(scope.last_checkpoint_id, str):
        return
    scope.seed(scope.last_checkpoint_id, messages)


# meiva:note
# The `configurable` mapping of a config, its entries read as `object` (langchain types them `Any`).
def _configurable(config: RunnableConfig) -> Mapping[str, object]:
    configurable = config.get("configurable")
    if configurable is None:
        raise KeyError("configurable")
    return object_mapping(configurable)


# meiva:note
# The thread a config reads or writes.
def _thread_id(config: RunnableConfig) -> str:
    return str(_configurable(config)["thread_id"])


def _invalidate_recovery_scopes(
    saver: BaseCheckpointSaver[str], thread_id: str, *, checkpoint_id: object = None
) -> None:
    scopes: dict[str, set[RecoveryReconstructionScope]] = getattr(
        saver, "_meiva_recovery_scopes", {}
    )
    for scope in scopes.get(thread_id, ()):
        if isinstance(checkpoint_id, str):
            scope.last_checkpoint_id = checkpoint_id
        scope.invalidate()


def _install_recovery_invalidation(saver: BaseCheckpointSaver[str]) -> None:
    if getattr(saver, "_meiva_recovery_invalidation", False):
        return
    saver._meiva_recovery_invalidation = True  # type: ignore[attr-defined]
    saver._meiva_recovery_scopes = {}  # type: ignore[attr-defined]
    orig_aput = saver.aput
    orig_aput_writes = saver.aput_writes
    orig_flush = getattr(saver, "_meiva_nstep_flush", None)

    async def aput(
        config: RunnableConfig,
        checkpoint: Checkpoint,
        metadata: CheckpointMetadata,
        new_versions: ChannelVersions,
    ) -> RunnableConfig:
        thread_id = _thread_id(config)
        cid = checkpoint.get("id")
        _invalidate_recovery_scopes(saver, thread_id, checkpoint_id=cid)
        try:
            return await orig_aput(config, checkpoint, metadata, new_versions)
        finally:
            _invalidate_recovery_scopes(saver, thread_id, checkpoint_id=cid)

    async def aput_writes(
        config: RunnableConfig,
        writes: Sequence[tuple[str, object]],
        task_id: str,
        task_path: str = "",
    ) -> None:
        thread_id = _thread_id(config)
        _invalidate_recovery_scopes(saver, thread_id)
        try:
            await orig_aput_writes(config, writes, task_id, task_path)
        finally:
            _invalidate_recovery_scopes(saver, thread_id)

    saver.aput = aput  # type: ignore[method-assign]
    saver.aput_writes = aput_writes  # type: ignore[method-assign]
    if orig_flush is not None:

        async def flush(thread_id: str, incarnation: RuntimeIncarnation | None = None) -> None:
            _invalidate_recovery_scopes(saver, thread_id)
            try:
                if incarnation is None:
                    await orig_flush(thread_id)
                else:
                    await orig_flush(thread_id, incarnation)
            finally:
                _invalidate_recovery_scopes(saver, thread_id)

        saver._meiva_nstep_flush = flush  # type: ignore[attr-defined]


@contextmanager
def recovery_reconstruction_scope(
    saver: BaseCheckpointSaver[str],
    thread_id: str,
    *,
    parent: RecoveryReconstructionScope | None = None,
) -> Generator[RecoveryReconstructionScope | None]:
    """Bound one reconstructed checkpoint when saver reads use delta reconstruction.

    Writes invalidate every active scope for their thread, including writes from
    tasks outside this scope. The one entry is cleared at exit.
    Callers bind the yielded scope via reader(); unbound reads stay uncached.
    An unwrapped saver has no reconstruction to cache.
    """
    if getattr(saver, "_meiva_delta_read_compat", False) is not True:
        # A saver without delta reads has no reconstruction to cache.
        yield None
        return
    if parent is not None:
        if not parent.active or parent.saver is not saver or parent.thread_id != thread_id:
            raise ValueError("checkpoint recovery parent does not match this active saver/thread")
        # Database recovery explicitly reuses its admitted turn's entry.
        yield parent
        return
    _install_recovery_invalidation(saver)
    scope = RecoveryReconstructionScope(saver=saver, thread_id=thread_id)
    scopes: dict[str, set[RecoveryReconstructionScope]] = getattr(
        saver, "_meiva_recovery_scopes", {}
    )
    if scopes.get(thread_id):
        raise RuntimeError(f"concurrent checkpoint recovery for thread {thread_id}")
    scopes.setdefault(thread_id, set()).add(scope)
    try:
        yield scope
    finally:
        scope.active = False
        scope.invalidate()
        scopes[thread_id].remove(scope)
        if not scopes[thread_id]:
            del scopes[thread_id]


def _coerce_group(group: Sequence[MessageLikeRepresentation]) -> list[BaseMessage] | None:
    """Coerce one write group through `add_messages`' conversion pipeline.

    Returns None when the group cannot take the append fast path (a raw chunk
    or otherwise unconvertible item keeps the exact per-write fallback).
    """
    try:
        return [message_chunk_to_message(m) for m in convert_to_messages(list(group))]
    except (NotImplementedError, ValueError):
        # `convert_to_messages` raises exactly these (unsupported item type; dict missing
        # role/content; unknown message type; pydantic ValidationError is a ValueError).
        return None


def _fast_append(
    state: object, groups: Sequence[Sequence[MessageLikeRepresentation]]
) -> list[BaseMessage] | None:
    """Append-only fast path: no removals, every id fresh and present.

    Value-identical to per-write `add_messages` application for this shape
    (each message is new, so merge order is concatenation order), at O(total
    messages) instead of O(messages x writes). Returns None on any write that
    needs the exact fallback: a `RemoveMessage`, a missing id, or an id that
    already exists (a replace).
    """
    if state is MISSING:
        base: list[BaseMessage] = []
    elif is_object_list(state):
        base = []
        for m in state:
            if not isinstance(m, BaseMessage) or m.id is None:
                return None
            base.append(m)
    else:
        return None
    seen = {m.id for m in base}
    flat: list[BaseMessage] = []
    for group in groups:
        msgs = _coerce_group(group)
        if msgs is None:
            return None
        for m in msgs:
            if isinstance(m, RemoveMessage) or m.id is None or m.id in seen:
                return None
            seen.add(m.id)
            flat.append(m)
    return [*base, *flat]


# meiva:note
# A value the message reducer (or a checkpoint's `messages` channel) holds, as the list of messages
# it must be.
def as_messages(value: object) -> list[BaseMessage]:
    if not is_object_list(value):
        raise TypeError(f"expected a message list, got {type(value).__name__}")
    messages = [m for m in value if isinstance(m, BaseMessage)]
    if len(messages) != len(value):
        raise TypeError("expected a list of messages")
    return messages


def fold_messages(state: object, writes: Sequence[object]) -> list[BaseMessage]:
    """`DeltaChannel` reducer: fold stored write values into the message list.

    Each write is a list of message-likes (or one message-like). Append-only
    folds take the fast path; everything else falls back to per-write
    `add_messages`, which is the exact semantics of the guarded production
    reducer minus its validation (the writes were validated at commit time).
    """
    groups = [message_group(w) for w in writes]
    fast = _fast_append(state, groups)
    if fast is not None:
        return fast
    if state is MISSING:
        result: list[BaseMessage] = []
    elif is_object_list(state):
        result = normalize_stored_message_ids(state)
    else:
        raise TypeError(f"expected a message list or MISSING as state, got {type(state).__name__}")
    for group in groups:
        left: list[MessageLikeRepresentation] = [*result]
        right: list[MessageLikeRepresentation] = [*normalize_message_group(group)]
        result = as_messages(add_messages(left, right))
    return result


def fold_history(entry: DeltaChannelHistory) -> list[BaseMessage]:
    """Fold one `DeltaChannelHistory` entry into the channel value.

    A `DeltaChannel` gives the exact runtime semantics for free: `seed` may be
    missing, a plain list, or a `_DeltaSnapshot` (unwrapped), and an
    `Overwrite` write resets the base the same way the runtime's replay does.
    """
    channel = DeltaChannel[list[BaseMessage]](fold_messages).from_checkpoint(
        normalize_stored_message_ids(object_mapping(entry).get("seed", MISSING))
    )
    channel.replay_writes(entry["writes"])
    try:
        return as_messages(normalize_stored_message_ids(object_of(channel.get)))
    except EmptyChannelError:
        return []


def _repair_kind(
    checkpoint: Checkpoint, metadata: Mapping[str, object]
) -> Literal["snapshot", "walk"] | None:
    """Which reconstruction (if any) this checkpoint needs, per module docstring."""
    stored = object_mapping(checkpoint["channel_values"]).get("messages", MISSING)
    if isinstance(stored, _DeltaSnapshot):
        return "snapshot"
    if stored is not MISSING:
        return None
    if "messages" not in checkpoint["channel_versions"]:
        return None
    if DELTA_COUNTERS_KEY not in (metadata or {}):
        return None
    return "walk"


# meiva:note
# The messages a reconstructed checkpoint carries, as the list they must be.
def _checkpoint_messages(checkpoint: Checkpoint) -> list[BaseMessage]:
    return as_messages(object_mapping(checkpoint["channel_values"])["messages"])


def _exact_config(tuple_: CheckpointTuple) -> RunnableConfig:
    """The tuple's config with its resolved checkpoint id made explicit.

    The explicit id keeps the history walk on its own SQL path: without it the
    saver resolves the id through `aget_tuple`, which the read wrapper patches
    (harmless but redundant work, and one more chance to re-enter repair).
    """
    existing = object_mapping(tuple_.config.get("configurable") or {})
    configurable: dict[str, object] = {
        "checkpoint_id": tuple_.checkpoint["id"],
        "checkpoint_ns": "",
        **existing,
    }
    config: RunnableConfig = {"configurable": configurable}
    return config


def _apply_reconstruction(
    checkpoint: Checkpoint,
    kind: Literal["snapshot", "walk"],
    entry: DeltaChannelHistory | None,
    span: ReadSpan,
) -> bool:
    """Replace a delta checkpoint's messages value with its plain equivalent."""
    if kind == "snapshot":
        stored = object_mapping(checkpoint["channel_values"])["messages"]
        if not isinstance(stored, _DeltaSnapshot):
            raise TypeError(f"expected _DeltaSnapshot, got {type(stored).__name__}")
        checkpoint["channel_values"]["messages"] = as_messages(held_value(stored))
        return True
    if entry is None or (not entry["writes"] and "seed" not in entry):
        raise RuntimeError("delta checkpoint messages history is missing")
    started = time.monotonic()
    span.phase = "fold"
    try:
        checkpoint["channel_values"]["messages"] = fold_history(entry)
    finally:
        span.fold_ms = (time.monotonic() - started) * 1000
    return True


class DeltaHistoryReader(Protocol):
    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]: ...


def reconstruct_delta_messages(
    checkpointer: DeltaHistoryReader,
    tuple_: CheckpointTuple,
    *,
    span: ReadSpan | None = None,
) -> bool:
    """Materialize a delta-written checkpoint's `messages` value, in place.

    Returns True when a value was injected. Safe to call on every read: it
    returns immediately for vanilla-written checkpoints and needs no saver
    call for a stored `_DeltaSnapshot` (which is unwrapped, not folded).
    """
    span = span or ReadSpan()
    checkpoint = tuple_.checkpoint
    normalize_checkpoint_message_ids(tuple_)
    kind = _repair_kind(checkpoint, tuple_.metadata or {})
    if kind is None:
        return False
    entry: DeltaChannelHistory | None = None
    if kind == "walk":
        started = time.monotonic()
        span.phase = "history_read"
        try:
            history = checkpointer.get_delta_channel_history(
                config=_exact_config(tuple_), channels=["messages"]
            )
        finally:
            span.history_read_ms = (time.monotonic() - started) * 1000
        entry = history.get("messages")
    else:
        span.phase = "snapshot"
    repaired = _apply_reconstruction(checkpoint, kind, entry, span)
    if repaired:
        log_reconstruction(tuple_, len(_checkpoint_messages(checkpoint)), span=span)
    return repaired


async def areconstruct_delta_messages(
    checkpointer: BaseCheckpointSaver[str], tuple_: CheckpointTuple, *, span: ReadSpan | None = None
) -> bool:
    """Async twin of `reconstruct_delta_messages`."""
    span = span or ReadSpan()
    checkpoint = tuple_.checkpoint
    normalize_checkpoint_message_ids(tuple_)
    kind = _repair_kind(checkpoint, tuple_.metadata or {})
    if kind is None:
        return False
    entry: DeltaChannelHistory | None = None
    if kind == "walk":
        started = time.monotonic()
        span.phase = "history_read"
        try:
            history = await checkpointer.aget_delta_channel_history(
                config=_exact_config(tuple_), channels=["messages"]
            )
        finally:
            span.history_read_ms = (time.monotonic() - started) * 1000
        entry = history.get("messages")
    else:
        span.phase = "snapshot"
    repaired = _apply_reconstruction(checkpoint, kind, entry, span)
    if repaired:
        log_reconstruction(tuple_, len(_checkpoint_messages(checkpoint)), span=span)
    return repaired


async def areconstruct_in_recovery(
    saver: BaseCheckpointSaver[str],
    tuple_: CheckpointTuple,
    read_generation: int | None,
    span: ReadSpan,
    scope: RecoveryReconstructionScope | None,
) -> bool:
    normalize_checkpoint_message_ids(tuple_)
    configurable = _configurable(tuple_.config)
    if (
        scope is None
        or not scope.active
        or scope.saver is not saver
        or scope.thread_id != str(configurable["thread_id"])
        or _repair_kind(tuple_.checkpoint, tuple_.metadata or {}) != "walk"
    ):
        return await areconstruct_delta_messages(saver, tuple_, span=span)

    key = (
        str(configurable["thread_id"]),
        tuple_.checkpoint["id"],
        str(configurable.get("checkpoint_ns", "")),
    )
    span.phase = "cache_lock"
    async with scope.lock:
        checkpoint = tuple_.checkpoint
        if scope.key == key and scope.messages is not None and read_generation == scope.generation:
            span.phase = "cache_copy"
            checkpoint["channel_values"]["messages"] = deepcopy(scope.messages)
            log_reconstruction(tuple_, len(scope.messages), cache_hit=True, span=span)
            return True
        generation = scope.generation
        repaired = await areconstruct_delta_messages(saver, tuple_, span=span)
        if repaired and scope.active and scope.generation == generation == read_generation:
            scope.key = key
            scope.messages = deepcopy(_checkpoint_messages(checkpoint))
        return repaired


def log_reconstruction(
    tuple_: CheckpointTuple | None,
    count: int | None,
    *,
    config: RunnableConfig | None = None,
    cache_hit: bool | None = False,
    outcome: Literal["success", "error", "cancelled"] = "success",
    failed_phase: str | None = None,
    elapsed_ms: float | None = None,
    error_type: str | None = None,
    span: ReadSpan,
) -> None:
    source_config = tuple_.config if tuple_ is not None else config or {}
    configurable = object_mapping(source_config.get("configurable") or {})
    checkpoint_id = (
        tuple_.checkpoint["id"] if tuple_ is not None else configurable.get("checkpoint_id")
    )
    logger.info(
        "[{label}] {body}",
        label="delta-read-compat",
        event="delta_read_compat",
        thread_id=configurable.get("thread_id"),
        checkpoint_id=checkpoint_id,
        checkpoint_ns=configurable.get("checkpoint_ns", ""),
        message_count=count,
        cache_hit=cache_hit,
        outcome=outcome,
        failed_phase=failed_phase,
        elapsed_ms=(time.monotonic() - span.started_at) * 1000
        if elapsed_ms is None
        else elapsed_ms,
        error_type=error_type,
        tuple_read_ms=span.tuple_read_ms,
        history_read_ms=span.history_read_ms,
        fold_ms=span.fold_ms,
        body=(
            f"{'reused' if cache_hit else 'reconstructed'} messages for thread={configurable.get('thread_id')}"
            f" checkpoint={checkpoint_id}: {count} messages"
            if outcome == "success"
            else f"{outcome} during {failed_phase} for thread={configurable.get('thread_id')}"
            f" checkpoint={checkpoint_id}"
        ),
    )


def wrap_saver_reads_with_delta_reconstruction(saver: BaseCheckpointSaver[str]) -> None:
    """Patch one saver instance so every tuple read returns reconstructed state.

    Both read entry points are patched (`get_tuple` / `aget_tuple`), so every
    caller — the pregel load, `aget_state`/`get_state` and their history
    walks, the startup inbound reconciler (`aget`) — is covered from one
    place. Idempotent, and the same instance-level patch pattern as the
    host's write wrappers. The history walk runs on the saver's own
    `get_delta_channel_history` path (an exact-checkpoint-id config), so it
    never re-enters the patched reads.
    """
    if getattr(saver, "_meiva_delta_read_compat", False):
        return
    saver._meiva_delta_read_compat = True  # type: ignore[attr-defined]
    orig_get_tuple = saver.get_tuple
    orig_aget_tuple = saver.aget_tuple

    def get_tuple(config: RunnableConfig) -> CheckpointTuple | None:
        span = ReadSpan()
        started = time.monotonic()
        tuple_ = None
        try:
            try:
                tuple_ = orig_get_tuple(config)
            finally:
                span.tuple_read_ms = (time.monotonic() - started) * 1000
            if tuple_ is not None:
                span.phase = "repair_detection"
                reconstruct_delta_messages(saver, tuple_, span=span)
            return tuple_
        except Exception as exc:
            log_reconstruction(
                tuple_,
                None,
                config=config,
                cache_hit=None,
                outcome="error",
                failed_phase=span.phase,
                elapsed_ms=(time.monotonic() - started) * 1000,
                error_type=type(exc).__name__,
                span=span,
            )
            raise

    async def aget_tuple(
        config: RunnableConfig, *, reconstruction: RecoveryReconstructionScope | None = None
    ) -> CheckpointTuple | None:
        span = ReadSpan()
        read_generation = reconstruction.generation if reconstruction is not None else None
        started = time.monotonic()
        tuple_ = None
        try:
            try:
                tuple_ = await orig_aget_tuple(config)
            finally:
                span.tuple_read_ms = (time.monotonic() - started) * 1000
            if tuple_ is not None:
                span.phase = "repair_detection"
                await areconstruct_in_recovery(saver, tuple_, read_generation, span, reconstruction)
            return tuple_
        except (Exception, asyncio.CancelledError) as exc:
            log_reconstruction(
                tuple_,
                None,
                config=config,
                cache_hit=None,
                outcome="cancelled" if isinstance(exc, asyncio.CancelledError) else "error",
                failed_phase=span.phase,
                elapsed_ms=(time.monotonic() - started) * 1000,
                error_type=type(exc).__name__,
                span=span,
            )
            raise

    wrap_history_identity_reads(saver)
    saver.get_tuple = get_tuple  # type: ignore[method-assign]
    saver.aget_tuple = aget_tuple  # type: ignore[method-assign]


def wrap_history_identity_reads(saver: BaseCheckpointSaver[str]) -> None:
    """State-history readers bypass get_tuple; normalize their raw tuples too."""
    orig_list: Callable[..., Iterator[CheckpointTuple]] = saver.list
    orig_alist: Callable[..., AsyncIterator[CheckpointTuple]] = saver.alist

    def list_tuples(*args: object, **kwargs: object) -> Generator[CheckpointTuple, None, None]:
        iterator = orig_list(*args, **kwargs)
        try:
            for tuple_ in iterator:
                normalize_checkpoint_message_ids(tuple_)
                yield tuple_
        finally:
            if isinstance(iterator, Generator):
                iterator.close()

    async def alist_tuples(*args: object, **kwargs: object) -> AsyncIterator[CheckpointTuple]:
        iterator = orig_alist(*args, **kwargs)
        try:
            async for tuple_ in iterator:
                normalize_checkpoint_message_ids(tuple_)
                yield tuple_
        finally:
            if isinstance(iterator, AsyncGenerator):
                await iterator.aclose()

    saver.list = list_tuples  # type: ignore[method-assign]
    saver.alist = alist_tuples  # type: ignore[method-assign]
