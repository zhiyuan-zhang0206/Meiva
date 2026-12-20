from __future__ import annotations

import json
import sys

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of


def read(method: str) -> dict[str, object]:
    request = object_of(json.loads, sys.stdin.readline())
    assert is_object_dict(request) and request.get("method") == method
    return request


def frame(**payload: object) -> str:
    return json.dumps({"jsonrpc": "2.0", **payload}) + "\n"


def update(text: str) -> str:
    return frame(method="session/update", params={"sessionId": "one", "update": {"text": text}})


def main() -> None:
    init = read("initialize")
    _ = sys.stdout.write(frame(id=init["id"], result={"protocolVersion": 1}))
    sys.stdout.flush()

    load = read("session/load")
    params = load["params"]
    assert is_object_dict(params) and params.get("sessionId") == "one"
    _ = sys.stdout.write(
        update("history")
        + frame(id=load["id"], result={})
        + update("live")
        + frame(id=999, result={}, error={"code": 0, "message": "both"})
        + update("after malformed envelope")
    )
    sys.stdout.flush()
    _ = sys.stderr.write("final stderr without a newline")


if __name__ == "__main__":
    main()
