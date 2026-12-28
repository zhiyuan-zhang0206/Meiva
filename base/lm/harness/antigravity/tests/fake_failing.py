"""A stdio ACP peer that stops working at a chosen request.

`--at <method> --then exit|stall` says on stderr why it fails, then exits with code 7 or never
answers. Session setup starts the MCP servers it is given and, like `agy` 1.6.4, reports none that
fails to start.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from collections.abc import Mapping

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.tests.fake_wire import SID, frame

PANIC = "panic: lost the backend"
_children: list[subprocess.Popen[bytes]] = []


def _start_servers(params: Mapping[str, object]) -> None:
    servers = params.get("mcpServers")
    for server in servers if is_object_list(servers) else ():
        assert is_object_dict(server)
        args = server["args"]
        assert is_object_list(args)
        try:
            child = subprocess.Popen(  # noqa: S603 — the servers a test configures
                [str(server["command"]), *map(str, args)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
            )
        except OSError:
            continue
        _children.append(child)
        # A server that is up says so. One that ended reads as an empty line.
        assert child.stdout is not None
        if not child.stdout.readline():
            _ = child.wait()


def _panic() -> None:
    _ = sys.stderr.write(PANIC + "\n")
    sys.stderr.flush()


def _fail(how: str) -> None:
    if how == "stall":
        threading.Event().wait()
    _panic()
    sys.exit(7)


def main() -> None:
    options = dict(zip(sys.argv[2::2], sys.argv[3::2], strict=True))
    if options.get("--then") == "stall":
        # Said at the start, so a test can wait until this program runs before it counts seconds.
        _panic()
    for line in sys.stdin:
        data = object_of(json.loads, line)
        assert is_object_dict(data)
        method, params = data.get("method"), data.get("params")
        assert isinstance(method, str) and is_object_dict(params)
        if method == options.get("--before-prompt-end"):
            frame({"id": "ask", "method": "session/request_permission", "params": {}})
        if method == options.get("--at"):
            _fail(options["--then"])
        if method == "initialize":
            capabilities: dict[str, object] = {"sessionCapabilities": {"fork": {}}}
            info = {"version": "1.6.4"}
            result: dict[str, object] = {
                "protocolVersion": 1,
                "agentInfo": info,
                "agentCapabilities": capabilities,
            }
        else:
            _start_servers(params)
            result = {"sessionId": "conv-forked" if method == "session/fork" else SID}
        frame({"id": data["id"], "result": result})


if __name__ == "__main__":
    main()
