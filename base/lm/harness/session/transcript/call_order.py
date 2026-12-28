"""Where a tool call and its output stand: as in the context of the model.

A model message holds all of its calls, and their outputs come after it, in the order of the calls.
Events and records do not always say so. Claude Code runs a call while the message is still written,
so it can report and record an output before the next call of the same message. Codex records a call
together with its output. The live rows and the record both follow the one rule of `call_place`, so
no row moves when a turn ends.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from itertools import takewhile

from base.api_contracts.harness.values import TimelineItem

_CALL, _OUTPUT = "tool_call", "tool_call_output"


@dataclass(frozen=True, slots=True)
class PlacedOutput:
    item_id: str
    # Whether its call still ran when the call that looks for a place was made.
    running: bool


def message_of_block(block: str | None) -> str | None:
    """The model message that a block key such as `<message>:<index>` names, if it does."""
    return None if block is None else block.rpartition(":")[0] or None


def call_of_output(output_id: str) -> str | None:
    """The item id of the call that this output belongs to: both end in the same key."""
    kind, _, key = output_id.partition(":")
    return f"{_CALL}:{key}" if kind == _OUTPUT and key else None


def call_place(outputs: Iterable[PlacedOutput], beside: Collection[str]) -> str | None:
    """The output that a new call goes directly before; None for the end.

    `outputs` are those that stand last, the last one first, and `beside` are the other calls of the
    same model message."""
    place: str | None = None
    for output in outputs:
        if output.running or call_of_output(output.item_id) in beside:
            place = output.item_id
    return place


def in_context_order(
    steps: Sequence[TimelineItem], messages: Mapping[str, str]
) -> tuple[TimelineItem, ...]:
    """The steps of a record; `messages` names the model message of a call, by item id.

    An output takes its place when its call is made, as its live row does."""
    outputs = {step.item_id: step for step in steps if step.kind == _OUTPUT}
    calls = {step.item_id for step in steps if step.kind == _CALL}
    together: dict[str, set[str]] = {}
    for call, message in messages.items():
        together.setdefault(message, set()).add(call)
    ordered: list[TimelineItem] = []
    ended: set[str] = set()
    for step in steps:
        if step.kind == _OUTPUT:
            ended.add(step.item_id)
            if call_of_output(step.item_id) in calls:
                continue
        if step.kind != _CALL:
            ordered.append(step)
            continue
        tail = [
            PlacedOutput(last.item_id, running=last.item_id not in ended)
            for last in takewhile(lambda last: last.kind == _OUTPUT, reversed(ordered))
        ]
        beside = together.get(messages.get(step.item_id, ""), ())
        place = call_place(tail, beside)
        behind = 0 if place is None else 1 + [output.item_id for output in tail].index(place)
        ordered.insert(len(ordered) - behind, step)
        if (output := outputs.get(_output_of_call(step.item_id))) is not None:
            ordered.append(output)
    return tuple(ordered)


def _output_of_call(call_id: str) -> str:
    return f"{_OUTPUT}:{call_id.partition(':')[2]}"
