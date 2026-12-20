from __future__ import annotations

from base.host.boundary.json_values import is_object_dict


def validate_envelope(payload: object) -> dict[str, object]:
    if not is_object_dict(payload) or payload.get("jsonrpc") != "2.0":
        raise ValueError("ACP stdout contains a frame outside JSON-RPC 2.0")
    request_id = payload.get("id")
    if request_id is not None and type(request_id) not in (int, float, str):
        raise ValueError("invalid JSON-RPC id")
    if "method" in payload:
        _validate_request(payload)
    else:
        _validate_response(payload)
    return payload


def _validate_request(payload: dict[str, object]) -> None:
    method = payload["method"]
    if not isinstance(method, str) or not method or "result" in payload or "error" in payload:
        raise ValueError("invalid JSON-RPC request")
    if "params" in payload and not isinstance(payload["params"], (list, dict)):
        raise ValueError("invalid JSON-RPC params")


def _validate_response(payload: dict[str, object]) -> None:
    if "id" not in payload or ("result" in payload) == ("error" in payload):
        raise ValueError("JSON-RPC response requires an id and exactly one of result or error")
    if "error" in payload:
        error = payload["error"]
        if (
            not is_object_dict(error)
            or type(error.get("code")) is not int
            or not isinstance(error.get("message"), str)
        ):
            raise ValueError("invalid JSON-RPC error")


def session_update(payload: dict[str, object], session_id: str | None) -> dict[str, object] | None:
    params = payload.get("params")
    if payload.get("method") != "session/update" or not is_object_dict(params):
        return None
    update = params.get("update")
    return update if params.get("sessionId") == session_id and is_object_dict(update) else None
