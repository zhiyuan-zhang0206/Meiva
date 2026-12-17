from __future__ import annotations

import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from meiva_builtins.plugins.meiva_usage.probes import (
    default_codex_rpc_runner,
    find_codex_binary,
)


def test_find_codex_binary_fallback_to_user_home(tmp_path: Path) -> None:
    local_bin = tmp_path / ".local" / "bin"
    local_bin.mkdir(parents=True)
    fake_codex = local_bin / "codex"
    fake_codex.write_text("#!/bin/sh\necho ok")
    fake_codex.chmod(0o755)

    found = find_codex_binary({}, user_home=tmp_path)
    assert found == str(fake_codex)


def test_codex_rpc_runner_interleaved_notifications_and_startup_noise(tmp_path: Path) -> None:
    mock_server = tmp_path / "mock_app_server.py"
    mock_server.write_text(
        """import json, sys

print("Codex app-server starting v1.0", flush=True)
print("Startup note: telemetry enabled", flush=True)

line1 = sys.stdin.readline()
req1 = json.loads(line1)
assert req1["id"] == 1

print(json.dumps({"jsonrpc": "2.0", "method": "notifications/startup", "params": {}}), flush=True)
print(json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "mock"}}}), flush=True)

line2 = sys.stdin.readline()
req2 = json.loads(line2)
assert req2["id"] == 2
assert req2["params"] is None

print(json.dumps({"jsonrpc": "2.0", "method": "notifications/indexing", "params": {}}), flush=True)
print(json.dumps({
    "jsonrpc": "2.0",
    "id": 2,
    "result": {
        "rateLimits": {
            "primary": {
                "usedPercent": 35.0,
                "windowDurationMins": 300,
            }
        }
    }
}), flush=True)
""",
        encoding="utf-8",
    )

    mock_codex = tmp_path / "mock_codex"
    mock_codex.write_text(
        f"#!{sys.executable}\nimport sys; exec(open({str(mock_server)!r}).read())\n"
    )
    mock_codex.chmod(0o755)

    def mock_finder(_env: Mapping[str, str], *, user_home: Path | None = None) -> str:
        del user_home
        return str(mock_codex)

    res = default_codex_rpc_runner(
        tmp_path / ".codex",
        environ={},
        timeout_s=5.0,
        binary_finder=mock_finder,
    )
    assert "rateLimits" in res
    rate_limits: Any = res["rateLimits"]
    assert rate_limits["primary"]["usedPercent"] == 35.0
