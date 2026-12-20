"""Materialize current-format Meiva Harness SQLite checkpoint messages for plain readers.

The `messages` channel is a LangGraph `DeltaChannel`: a checkpoint carries either
no messages value (its writes replay from the nearest snapshot), a stored
`_DeltaSnapshot`, or a plain pre-delta value. Plain readers of a Meiva Harness
checkpoint need the message list, so they fold the delta chain on read.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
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
from langgraph.checkpoint.base import Checkpoint, CheckpointTuple, DeltaChannelHistory
from langgraph.checkpoint.serde.types import _DeltaSnapshot
from langgraph.errors import EmptyChannelError
from langgraph.graph.message import add_messages

from base.host.boundary.json_values import is_object_list
from base.host.boundary.untyped import object_mapping, object_of
from base.native_process.runtime_incarnation import RuntimeIncarnation
from meiva_harness.messages.identity import (
    held_value,
    message_group,
    normalize_checkpoint_message_ids,
    normalize_message_group,
    normalize_stored_message_ids,
)

DELTA_COUNTERS_KEY = "counters_since_delta_snapshot"
"""Checkpoint-metadata key carrying per-channel delta replay counters."""
CHECKPOINT_INCARNATION = "__meiva_runtime_incarnation"


def checkpoint_incarnation(config: RunnableConfig) -> RuntimeIncarnation | None:
    configurable = config.get("configurable", {})
    if not isinstance(configurable, Mapping):
        raise TypeError("Invalid checkpoint writer identity")
    value = configurable.get(CHECKPOINT_INCARNATION)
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


def _coerce_group(group: Sequence[MessageLikeRepresentation]) -> list[BaseMessage] | None:
    try:
        return [message_chunk_to_message(m) for m in convert_to_messages(list(group))]
    except (NotImplementedError, ValueError):
        return None


def _fast_append(
    state: object, groups: Sequence[Sequence[MessageLikeRepresentation]]
) -> list[BaseMessage] | None:
    if state is MISSING:
        base: list[BaseMessage] = []
    elif is_object_list(state):
        base = []
        for message in state:
            if not isinstance(message, BaseMessage) or message.id is None:
                return None
            base.append(message)
    else:
        return None
    seen = {message.id for message in base}
    flat: list[BaseMessage] = []
    for group in groups:
        messages = _coerce_group(group)
        if messages is None:
            return None
        for message in messages:
            if isinstance(message, RemoveMessage) or message.id is None or message.id in seen:
                return None
            seen.add(message.id)
            flat.append(message)
    return [*base, *flat]


def as_messages(value: object) -> list[BaseMessage]:
    if not is_object_list(value):
        raise TypeError(f"expected a message list, got {type(value).__name__}")
    messages = [message for message in value if isinstance(message, BaseMessage)]
    if len(messages) != len(value):
        raise TypeError("expected a list of messages")
    return messages


def fold_messages(state: object, writes: Sequence[object]) -> list[BaseMessage]:
    groups = [message_group(write) for write in writes]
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


def _exact_config(tuple_: CheckpointTuple) -> RunnableConfig:
    existing = object_mapping(tuple_.config.get("configurable") or {})
    configurable: dict[str, object] = {
        "checkpoint_id": tuple_.checkpoint["id"],
        "checkpoint_ns": "",
        **existing,
    }
    return {"configurable": configurable}


def _apply_reconstruction(
    checkpoint: Checkpoint,
    kind: Literal["snapshot", "walk"],
    entry: DeltaChannelHistory | None,
) -> None:
    if kind == "snapshot":
        stored = object_mapping(checkpoint["channel_values"])["messages"]
        if not isinstance(stored, _DeltaSnapshot):
            raise TypeError(f"expected _DeltaSnapshot, got {type(stored).__name__}")
        checkpoint["channel_values"]["messages"] = as_messages(held_value(stored))
        return
    if entry is None or (not entry["writes"] and "seed" not in entry):
        raise RuntimeError("delta checkpoint messages history is missing")
    checkpoint["channel_values"]["messages"] = fold_history(entry)


class DeltaHistoryReader(Protocol):
    def get_delta_channel_history(
        self, *, config: RunnableConfig, channels: Sequence[str]
    ) -> Mapping[str, DeltaChannelHistory]: ...


def reconstruct_delta_messages(checkpointer: DeltaHistoryReader, tuple_: CheckpointTuple) -> bool:
    """Materialize a delta-written checkpoint's `messages` value, in place."""
    checkpoint = tuple_.checkpoint
    normalize_checkpoint_message_ids(tuple_)
    kind = _repair_kind(checkpoint, tuple_.metadata or {})
    if kind is None:
        return False
    entry: DeltaChannelHistory | None = None
    if kind == "walk":
        history = checkpointer.get_delta_channel_history(
            config=_exact_config(tuple_), channels=["messages"]
        )
        entry = history.get("messages")
    _apply_reconstruction(checkpoint, kind, entry)
    return True
