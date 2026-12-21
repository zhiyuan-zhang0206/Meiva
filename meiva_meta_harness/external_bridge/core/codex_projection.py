"""Project one Codex turn using durable provider turn, item and input identities."""

from dataclasses import replace

from base.api_contracts.external_bridge.wire import BridgeArp, BridgeProjection
from base.api_contracts.harness.arp.events import HarnessCause, TurnOrigin, TurnStarted
from base.api_contracts.harness.values import TimelineItem
from base.lm.harness.codex.desktop import DesktopTurn, Frame, input_key, input_text, required_id
from base.lm.harness.codex.frames import JsonObject, as_object
from base.lm.harness.codex.mapping import assistant_text, item_event, text_delta
from base.lm.harness.codex.turns import TurnRecord, settle
from base.lm.harness.session import SessionTotals

from .codex_state import CodexEdit, NativeInput, TurnView

_MAX_TEXT = 128 * 1024


def _projection(turn_id: str, item: JsonObject, native: NativeInput | None) -> TimelineItem | None:
    item_id = required_id(item.get("id"))
    if item.get("type") == "userMessage":
        kind, text = "user_message", input_text(item)
        source = "bridge" if native is not None else "native"
    elif (reply := assistant_text(item)) is not None:
        kind, text, source = "assistant_message", reply, None
    else:
        return None
    raw = text.encode()
    excerpt = raw[:_MAX_TEXT].decode(errors="ignore") + "\n[Provider record excerpt]"
    return TimelineItem(
        item_id=f"{turn_id}:{item_id}",
        kind=kind,
        source=source,
        payload=text if len(raw) <= _MAX_TEXT else excerpt,
        reply_mode="bridge" if kind == "assistant_message" else None,
    )


def _start(
    edit: CodexEdit, turn_id: str, view: TurnView, item: JsonObject, native: NativeInput | None
) -> None:
    if view.origin is not None:
        return
    opening = native if native is not None and native.expected is None else None
    if opening is not None:
        view.origin = "bridge"
    else:
        view.origin = (
            "native" if item.get("type") == "userMessage" and native is None else "unknown"
        )
    edit.payloads.append(
        BridgeArp(
            event=TurnStarted(
                turn_id=turn_id,
                origin=TurnOrigin.INPUT if opening is not None else TurnOrigin.HARNESS,
                keys=(opening.operation,) if opening is not None else (),
                generation=edit.generation,
                cause=None if opening is not None else HarnessCause.UNKNOWN,
                detail=view.origin,
                provider_turn_id=turn_id,
            )
        )
    )


def _input(edit: CodexEdit, turn_id: str, item: JsonObject) -> NativeInput | None:
    key = input_key(item)
    native = edit.for_key(key) if key is not None else None
    if native is None or native.rejected:
        return None
    if native.expected not in (None, turn_id) or native.admitted not in (None, turn_id):
        return None
    return native


def _put_item(edit: CodexEdit, turn: str, view: TurnView, item: JsonObject) -> None:
    native = _input(edit, turn, item)
    _start(edit, turn, view, item, native)
    if native is not None:
        edit.in_context(native, turn, required_id(item.get("id")))
    timeline = _projection(turn, item, native)
    if timeline is None:
        return
    item_id = required_id(item.get("id"))
    prior = view.items.get(item_id)
    if prior is not None and prior.item.source == "bridge" and timeline.source == "native":
        # A history response can omit a key that the same stable item already echoed live.
        timeline = timeline.model_copy(update={"source": "bridge"})
    if prior is not None and prior.item == timeline:
        return
    position = prior.position if prior is not None else edit.point.offset + 1
    if prior is None:
        edit.point = replace(edit.point, offset=position)
    projection = BridgeProjection(
        provider_turn_id=turn, provider_item_id=item_id, position=position, item=timeline
    )
    view.items[item_id] = projection
    edit.payloads.append(projection)


def project_turn(edit: CodexEdit, turn: DesktopTurn, *, thread_id: str) -> None:
    view = edit.turn(turn.id)
    for item in turn.items:
        _put_item(edit, turn.id, view, item)
    if not view.completed and turn.status != "inProgress":
        _start(edit, turn.id, view, {}, None)
        record = TurnRecord(
            parts=tuple(
                projection.item.payload
                for projection in view.items.values()
                if projection.item.kind == "assistant_message"
            )
        )
        result = settle(
            turn_id=turn.id,
            session_id=thread_id,
            turn=turn.model_dump(by_alias=True),
            record=record,
            totals=SessionTotals(),
        )
        edit.payloads.append(BridgeArp(event=replace(result.completed, generation=edit.generation)))
        view.completed = True
    edit.put_turn(turn.id, view)


def project_frame(edit: CodexEdit, frame: Frame, *, thread_id: str) -> None:
    method, params = frame
    if method in {"turn/started", "turn/completed"}:
        raw = as_object(params.get("turn"))
        project_turn(edit, DesktopTurn.model_validate(raw), thread_id=thread_id)
        return
    if method == "thread/status/changed":
        return
    turn_id = required_id(params.get("turnId"))
    view = edit.turn(turn_id)
    item = as_object(params.get("item"))
    if method == "item/completed":
        _put_item(edit, turn_id, view, item)
    if not view.completed:
        _live_events(edit, method, params, view, turn_id)
    edit.put_turn(turn_id, view)


def _live_events(
    edit: CodexEdit, method: str, params: JsonObject, view: TurnView, turn_id: str
) -> None:
    if method == "item/agentMessage/delta":
        _start(edit, turn_id, view, {}, None)
        events = text_delta(params, turn_id)
    else:
        phase = "started" if method == "item/started" else "completed"
        events = item_event(params, phase=phase, turn_id=turn_id)
        if events:
            _start(edit, turn_id, view, {}, None)
    edit.payloads.extend(BridgeArp(event=event) for event in events)
