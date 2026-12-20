from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of

type JsonObject = dict[str, object]

DEFAULT_CONTROL_TIMEOUT_SECONDS = 60.0
MAX_FRAME_BYTES = 64 * 1024 * 1024


# meiva:note
# `TransportClosedError` means the Claude CLI child is gone so no further
# control exchange can complete; `ControlRequestError` carries an explicit error
# reply from the CLI for one control request. Both stay standard `RuntimeError`
# subclasses with no third-party exception dependency.
class TransportClosedError(RuntimeError):
    pass


class ControlRequestError(RuntimeError):
    def __init__(self, request_id: str, message: str) -> None:
        super().__init__(f"Claude control request {request_id} failed: {message}")
        self.request_id = request_id
        self.message = message


def encode(message: Mapping[str, object]) -> bytes:
    return (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")


def _control_request_frame(
    request_id: str, subtype: str, payload: Mapping[str, object] | None = None
) -> JsonObject:
    body: JsonObject = dict(payload) if payload is not None else {}
    body["subtype"] = subtype
    return {
        "type": "control_request",
        "request_id": request_id,
        "request": body,
    }


def initialize_request(request_id: str) -> JsonObject:
    return _control_request_frame(request_id, "initialize", {"hooks": None})


def interrupt_request(request_id: str) -> JsonObject:
    return _control_request_frame(request_id, "interrupt")


def stop_task_request(request_id: str, task_id: str) -> JsonObject:
    return _control_request_frame(request_id, "stop_task", {"task_id": task_id})


def control_error_response(request_id: str, reason: str) -> JsonObject:
    return {
        "type": "control_response",
        "response": {
            "subtype": "error",
            "request_id": request_id,
            "error": reason,
        },
    }


@dataclass(frozen=True, slots=True)
class ControlResponse:
    request_id: str
    subtype: str
    response: JsonObject
    error: str | None = None

    def outcome(self) -> JsonObject | ControlRequestError:
        if self.subtype == "success":
            return self.response
        return ControlRequestError(self.request_id, self.error or self.subtype)


@dataclass(frozen=True, slots=True)
class ControlRequest:
    request_id: str
    subtype: str
    request: JsonObject


@dataclass(frozen=True, slots=True)
class MessageFrame:
    data: JsonObject


type InboundFrame = ControlResponse | ControlRequest | MessageFrame

_IGNORED_FRAME_TYPES = frozenset({"control_cancel_request", "transcript_mirror"})


# meiva:note
# Classify one complete NDJSON line from the Claude CLI stdout. Blank lines and
# control bookkeeping frames that carry no session event return None. Unknown
# top-level JSON frame types return `MessageFrame` so newer CLI builds stay
# forward-compatible; malformed JSON, non-object payloads, invalid UTF-8 and
# frames missing a string `type` fail closed with `ValueError`.
# meiva:link base/lm/harness/claude/docs/claude.md
def classify(line: bytes) -> InboundFrame | None:
    stripped = line.decode("utf-8").strip()
    if not stripped:
        return None
    value = object_of(json.loads, stripped)
    if not is_object_dict(value):
        raise ValueError("Claude stdout frame must be a JSON object")
    frame_type = value.get("type")
    if not isinstance(frame_type, str) or not frame_type:
        raise ValueError("Claude stdout frame missing string 'type' field")
    if frame_type == "control_response":
        return _control_response(value)
    if frame_type == "control_request":
        return _control_request(value)
    if frame_type in _IGNORED_FRAME_TYPES:
        return None
    return MessageFrame(data=value)


def _control_response(frame: JsonObject) -> ControlResponse:
    response = frame.get("response")
    if not is_object_dict(response):
        raise ValueError("Claude control_response frame missing object 'response' field")
    request_id = response.get("request_id")
    subtype = response.get("subtype")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("Claude control_response missing string 'request_id'")
    if not isinstance(subtype, str) or not subtype:
        raise ValueError("Claude control_response missing string 'subtype'")
    payload = response.get("response")
    error = response.get("error")
    return ControlResponse(
        request_id=request_id,
        subtype=subtype,
        response=payload if is_object_dict(payload) else {},
        error=error if isinstance(error, str) else None,
    )


def _control_request(frame: JsonObject) -> ControlRequest:
    request_id = frame.get("request_id")
    request = frame.get("request")
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("Claude control_request missing string 'request_id'")
    if not is_object_dict(request):
        raise ValueError("Claude control_request missing object 'request' field")
    subtype = request.get("subtype")
    return ControlRequest(
        request_id=request_id,
        subtype=subtype if isinstance(subtype, str) else "",
        request=request,
    )
