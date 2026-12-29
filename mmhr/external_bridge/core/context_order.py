"""Where a new item of a session's record stands: as in the context of the model.

A reader names for each new item the one before it, and the Host puts the item directly behind that
one. Most items follow the item read last. A call goes before the outputs that `call_place` names,
and an output goes behind the outputs of the calls made before its own.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from base.api_contracts.harness.values import work_item_id
from base.api_contracts.host.transport.external_bridge import BridgeItemRef
from base.lm.harness.session.transcript.call_order import (
    PlacedOutput,
    call_place,
)
from base.lm.harness.session.transcript.drafts import DraftKind, TimelineDraft


@dataclass(frozen=True, slots=True)
class Place:
    """The item that a new one follows, and for an output its call."""

    follows: BridgeItemRef | None
    output_of: BridgeItemRef | None = None


@dataclass(frozen=True, slots=True)
class _Output:
    ref: BridgeItemRef
    call_id: str
    # The place of its call among all calls, and the model message that made it, if known.
    number: int
    message: str | None


@dataclass(slots=True)
class _Group:
    """Calls that stand together, named by the last of them, and the outputs behind them."""

    last_call: BridgeItemRef
    outputs: list[_Output] = field(default_factory=list)

    def before(self, place: int) -> BridgeItemRef:
        return self.outputs[place - 1].ref if place else self.last_call

    @property
    def last(self) -> BridgeItemRef:
        return self.before(len(self.outputs))


@dataclass(frozen=True, slots=True)
class _OpenCall:
    ref: BridgeItemRef
    number: int
    message: str | None
    group: _Group


def _never(_call_id: str) -> bool:
    return False


@dataclass(slots=True)
class ContextOrder:
    """The items read so far. Each method adds a new one and returns its place."""

    # The item that stands last.
    last: BridgeItemRef | None = None
    # The group that stands last, if no other item came after it.
    _tail: _Group | None = field(default=None, init=False)
    # The calls without an output, by call id.
    _open: dict[str, _OpenCall] = field(default_factory=dict, init=False)
    _calls: int = field(default=0, init=False)

    def draft(
        self, ref: BridgeItemRef, draft: TimelineDraft, *, message: str | None = None
    ) -> Place:
        """An item read from a record file, which holds an output only once its call has ended."""
        match draft.kind, draft.tool_use_id:
            case DraftKind.TOOL_CALL, str() as call_id:
                return self.call(ref, call_id, message=message)
            case DraftKind.TOOL_CALL_OUTPUT, str() as call_id:
                return self.output(ref, call_id)
            case _:
                return self.item(ref)

    def item(self, ref: BridgeItemRef) -> Place:
        """An item that is neither a call nor an output."""
        before, self.last, self._tail = self.last, ref, None
        return Place(before)

    def call(
        self,
        ref: BridgeItemRef,
        call_id: str,
        *,
        message: str | None = None,
        still_ran: Callable[[str], bool] = _never,
    ) -> Place:
        """A call of `message`; `still_ran` tells whether an earlier call ran when it was made."""
        tail = self._tail
        at = 0 if tail is None else _place_among(tail.outputs, message, still_ran)
        before = self.last if tail is None else tail.before(at)
        if tail is not None and at == 0:
            tail.last_call = ref
        else:
            moved = [] if tail is None else tail.outputs[at:]
            if tail is not None:
                del tail.outputs[at:]
            tail = _Group(ref, moved)
        self._calls += 1
        self._open[call_id] = _OpenCall(ref, self._calls, message, tail)
        self._tail, self.last = tail, tail.last
        return Place(before)

    def output(self, ref: BridgeItemRef, call_id: str) -> Place:
        """The output of a call; one whose call was not read is like any other item."""
        call = self._open.pop(call_id, None)
        if call is None:
            return self.item(ref)
        outputs = call.group.outputs
        later = (at for at, output in enumerate(outputs) if output.number > call.number)
        at = next(later, len(outputs))
        before = call.group.before(at)
        outputs.insert(at, _Output(ref, call_id, call.number, call.message))
        if call.group is self._tail:
            self.last = call.group.last
        return Place(before, output_of=call.ref)


def _place_among(
    outputs: Sequence[_Output], message: str | None, still_ran: Callable[[str], bool]
) -> int:
    """How many of the outputs that stand last a new call of `message` leaves before it."""
    ids = [work_item_id("tool_call_output", output.call_id) for output in outputs]
    placed = [
        PlacedOutput(item_id, still_ran(output.call_id))
        for item_id, output in zip(ids, outputs, strict=True)
    ]
    beside = {
        work_item_id("tool_call", output.call_id)
        for output in outputs
        if message is not None and output.message == message
    }
    place = call_place(reversed(placed), beside)
    return len(ids) if place is None else ids.index(place)
