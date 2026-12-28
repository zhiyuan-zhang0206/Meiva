from __future__ import annotations

import sys
from pathlib import Path

import pytest

from base.lm.harness.codex.frames import JsonRpcError, TransportClosedError
from base.lm.harness.codex.session import probe_account_and_models

REFUSES = """import json, sys
request = json.loads(sys.stdin.readline())
error = {"code": -32600, "message": "not supported"}
print(json.dumps({"id": request["id"], "error": error}), flush=True)
sys.stdin.read()
"""


@pytest.mark.parametrize(
    ("body", "failure"),
    [("", (TransportClosedError, OSError)), (REFUSES, JsonRpcError)],
    ids=["exits", "refuses"],
)
async def test_a_failed_probe_raises_the_failure_itself(
    tmp_path: Path,
    body: str,
    failure: type[Exception] | tuple[type[Exception], ...],
) -> None:
    binary = tmp_path / "codex"
    _ = binary.write_text(f"#!{sys.executable}\n{body}")
    binary.chmod(0o755)
    with pytest.raises(failure):
        _ = await probe_account_and_models(str(binary), cwd=tmp_path, environ={}, timeout=20)
