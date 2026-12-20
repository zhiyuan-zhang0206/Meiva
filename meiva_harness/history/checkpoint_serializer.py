# meiva:note
# The checkpoint serializer: the framework allowlist plus pre-split envelope detection.
#
# Checkpoints written before the channel models moved to `meiva_harness.agent.state_channels` carry
# `("meiva_harness.agent.state", "<Name>")` ext envelopes. Those pairs are no longer allowlisted, and the
# stock serializer would hand back the raw dict for each, silently breaking the channel.
# `CheckpointSerializer` raises on load instead, so the thread that holds one fails visibly.

from __future__ import annotations

import ormsgpack
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from base.host.boundary.untyped import object_of

_PRE_SPLIT_MODULE = "meiva_harness.agent.state"
# msgpack fixstr header (length 11) + the module name: the prefix of a pre-split envelope tuple.
_PRE_SPLIT_PREFIX = b"\xab" + _PRE_SPLIT_MODULE.encode()


class PreSplitCheckpointEnvelopeError(ValueError):
    """A checkpoint blob names a pre-split ``meiva_harness.agent.state`` type."""


def _names_pre_split_type(blob: bytes) -> bool:
    found = False

    def probe(_code: int, data: bytes) -> None:
        nonlocal found
        try:
            payload = object_of(
                ormsgpack.unpackb, data, ext_hook=probe, option=ormsgpack.OPT_NON_STR_KEYS
            )
        except ormsgpack.MsgpackDecodeError:
            return
        if isinstance(payload, tuple | list):
            items: list[object] = [*payload]
            if items and items[0] == _PRE_SPLIT_MODULE:
                found = True
        return

    try:
        ormsgpack.unpackb(blob, ext_hook=probe, option=ormsgpack.OPT_NON_STR_KEYS)
    except ormsgpack.MsgpackDecodeError:
        return False
    return found


# meiva:note
# Refuses pre-split `meiva_harness.agent.state` envelopes.
class CheckpointSerializer(JsonPlusSerializer):
    def loads_typed(self, data: tuple[str, bytes]) -> object:
        tag, blob = data
        if tag == "msgpack" and _PRE_SPLIT_PREFIX in blob and _names_pre_split_type(blob):
            raise PreSplitCheckpointEnvelopeError(
                "checkpoint holds a pre-split legacy ('meiva_harness.agent.state', <Name>) envelope, which is "
                "no longer readable; delete the checkpoint rows (checkpoints, checkpoint_blobs, "
                "checkpoint_writes) of the thread that holds it"
            )
        return object_of(super().loads_typed, data)
