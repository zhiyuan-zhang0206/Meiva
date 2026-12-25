from __future__ import annotations

import os
import sys

import pytest

from scripts.ci import rust_bridge_parity_check


def test_parity_check_passes_against_python_mcp_wrappers() -> None:
    env = dict(os.environ)
    assert rust_bridge_parity_check.main(["--python-wrappers"], env) == 0


def test_parity_check_rejects_unnormalized_snake_case_reply() -> None:
    bad_tools = [
        {
            "name": "snake_tool",
            "input_schema": {"type": "object"},
        },
        {"name": "missing_schema_tool", "inputSchema": {"type": "object"}},
        {"name": "mixed_schema_tool", "inputSchema": {"type": "object", "title": "camel"}},
    ]
    replies: list[dict[str, object]] = [
        {
            "id": 1,
            "result": {
                "protocolVersion": "2025-06-18",
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "chrome", "version": "1.0.0"},
            },
        },
        {"id": 2, "result": {}},
        {"id": 3, "result": {"tools": bad_tools}},
        {"id": 4, "result": {"content": [], "isError": False, "structuredContent": {"ok": True}}},
    ]
    with pytest.raises(AssertionError, match="snake_case tool keys leaked"):
        rust_bridge_parity_check.verify_responses(
            "browser",
            replies,
            [{"id": 1, "method": "list_tools"}, {"id": 2, "method": "call_tool"}],
            expected_agent_id=None,
        )


def test_parity_check_rejects_missing_binary() -> None:
    with pytest.raises(AssertionError, match="bridge binary not found"):
        _ = rust_bridge_parity_check.main(
            ["--binary", f"{sys.prefix}/does-not-exist-bridge"],
            dict(os.environ),
        )
