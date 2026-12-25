import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.host.env.agent_env import AGENT_ID_ENV, CHROME_MCP_SOCKET_ENV
from meiva.support.context.tests.agents import agent_uuid

_INITIALIZE = {
    "protocolVersion": "2025-06-18",
    "capabilities": {},
    "clientInfo": {"name": "test", "version": "0"},
}


def test_the_stdio_bridge_sends_its_agent_to_the_shared_daemon() -> None:
    """Without it the daemon neither groups the Agent's tabs nor ever closes them."""
    received: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory(prefix="mh-bw-", dir="/tmp") as td:
        path = Path(td) / "chrome.sock"
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(str(path))
        listener.listen(1)
        listener.settimeout(30)

        def serve() -> None:
            connection = listener.accept()[0]
            with connection, connection.makefile("rwb") as stream:
                request = object_of(json.loads, stream.readline())
                assert is_object_dict(request)
                received.append(request)
                reply = json.dumps({"id": request["id"], "ok": True, "result": list[str]()})
                _ = stream.write((reply + "\n").encode())
                stream.flush()

        daemon = threading.Thread(target=serve, daemon=True)
        daemon.start()
        bridge = subprocess.Popen(
            [sys.executable, "-m", "meiva_meta_harness.desktop.browser.mcp_wrapper"],
            env={
                **os.environ,
                CHROME_MCP_SOCKET_ENV: str(path),
                AGENT_ID_ENV: str(agent_uuid(7)),
            },
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
        )
        try:
            assert bridge.stdin is not None and bridge.stdout is not None
            for message in (
                {"id": 1, "method": "initialize", "params": _INITIALIZE},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/list"},
            ):
                _ = bridge.stdin.write(json.dumps({"jsonrpc": "2.0", **message}) + "\n")
                bridge.stdin.flush()
                if "id" in message:
                    reply_line = object_of(bridge.stdout.readline)
                    assert isinstance(reply_line, str)
                    reply = object_of(json.loads, reply_line)
                    assert is_object_dict(reply)
                    assert reply["id"] == message["id"]
        finally:
            bridge.kill()
            _ = bridge.wait()
            listener.close()
    assert received[0]["agent_id"] == str(agent_uuid(7))
