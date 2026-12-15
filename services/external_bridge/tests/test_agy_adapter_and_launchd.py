from __future__ import annotations

import hashlib
import http.server
import json
import os
import plistlib
import threading
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.lm.harness.session.transcript import RawRow
from base.lm.harness.session.transcript.entries import Reasoning, ToolCall
from services.external_bridge import (
    PLANNED_PROVIDERS,
    SUPPORTED_PROVIDERS,
    BridgeCliContext,
    ProviderBuildOptions,
    build_parser,
    build_provider_adapter,
    default_transcript_path,
    plist_label,
    run_cli,
)
from services.external_bridge.providers.antigravity import (
    AntigravityRuntimeAdapter,
    FakeAgyConversationPort,
    HttpAgyConversationPort,
)

_CSRF_TOKEN = "csrf-" + hashlib.sha256(b"csrf-fixture").hexdigest()[:16]
_MCP_TOKEN = "tok-" + hashlib.sha256(b"mcp-fixture").hexdigest()
_OBJ = TypeAdapter(dict[str, object])


async def test_http_agy_port_and_adapter_deliver_wake_nonblocking() -> None:
    seen: list[tuple[str, dict[str, object]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-codeium-csrf-token") == _CSRF_TOKEN
        method = request.url.path.rsplit("/", 1)[-1]
        payload = _OBJ.validate_python(object_of(json.loads, request.content.decode("utf-8")))
        seen.append((method, dict(payload)))
        if method == "GetCascadeTrajectory":
            return httpx.Response(
                200,
                json={
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "numTotalSteps": 3,
                    "trajectory": {"steps": []},
                },
            )
        if method == "SendUserCascadeMessage":
            return httpx.Response(200, json={})
        raise AssertionError(f"unexpected method {method}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
        port = HttpAgyConversationPort.from_endpoint(
            ls_address="http://127.0.0.1:43210/",
            csrf_token=_CSRF_TOKEN,
            http_client=http,
        )
        adapter = AntigravityRuntimeAdapter(port=port, make_uuid=lambda: "msg-uuid-1")
        assert adapter.provider == "antigravity"
        state = await adapter.bind("conv-99")
        assert state.session_id == "conv-99"
        assert state.run_state == "RUN_STATE_IDLE"
        receipt = await adapter.deliver_wake("conv-99", "wake up")
        assert receipt.session_id == "conv-99"
        assert receipt.client_message_id == "msg-uuid-1"
        assert receipt.accepted is True
        assert await adapter.interrupt("conv-99") is None

    assert seen == [
        ("GetCascadeTrajectory", {"cascadeId": "conv-99"}),
        (
            "SendUserCascadeMessage",
            {
                "cascadeId": "conv-99",
                "items": [{"text": "wake up"}],
                "clientMessageId": "msg-uuid-1",
            },
        ),
    ]


def test_adapter_parse_transcript_rows_reuses_antigravity_parser() -> None:
    adapter = AntigravityRuntimeAdapter(port=FakeAgyConversationPort(), make_uuid=lambda: "u-1")
    rows = [
        RawRow(
            start=0,
            end=100,
            row={
                "type": "PLANNER_RESPONSE",
                "status": "DONE",
                "step_index": 1,
                "created_at": "2026-12-15T10:00:00Z",
                "thinking": "Planning fix",
                "meiva_reasoning_ms": 200,
                "tool_calls": [{"name": "read_file", "args": {"Path": "/work/a.py"}}],
            },
        )
    ]
    next_cursor, entries = adapter.parse_transcript_rows(rows, None)
    assert next_cursor is not None
    assert isinstance(entries[0], Reasoning)
    assert isinstance(entries[1], ToolCall)


def test_registry_adapter_lookup_and_paths(tmp_path: Path) -> None:
    assert "antigravity" in SUPPORTED_PROVIDERS
    assert set(PLANNED_PROVIDERS) == {"claude", "codex"}

    adapter = build_provider_adapter(
        ProviderBuildOptions(
            provider="antigravity",
            make_uuid=lambda: "u-1",
            ls_address="127.0.0.1:4567",
            csrf_token=_CSRF_TOKEN,
        )
    )
    assert adapter.provider == "antigravity"

    with pytest.raises(NotImplementedError):
        _ = build_provider_adapter(ProviderBuildOptions(provider="claude", make_uuid=lambda: "u-1"))
    with pytest.raises(ValueError, match="Unknown external bridge provider"):
        _ = build_provider_adapter(
            ProviderBuildOptions(provider="unknown", make_uuid=lambda: "u-1")
        )

    resolved = default_transcript_path(
        "antigravity",
        "conv-abc",
        home_dir=tmp_path,
    )
    assert resolved == (
        tmp_path
        / ".gemini"
        / "antigravity"
        / "brain"
        / "conv-abc"
        / ".system_generated"
        / "logs"
        / "transcript.jsonl"
    )


def test_launchd_cli_generation(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    _ = token_file.write_text(_MCP_TOKEN, encoding="utf-8")
    state_dir = tmp_path / "state"
    launch_dir = tmp_path / "LaunchAgents"
    ctx = BridgeCliContext(
        environ={},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
    )
    code = run_cli(
        [
            "--provider",
            "antigravity",
            "--mcp-url",
            "https://meiva.example/mcp",
            "--token-file",
            str(token_file),
            "--agent-alias",
            "12",
            "--session-id",
            "conv-xyz",
            "--state-dir",
            str(state_dir),
            "--ls-address",
            "127.0.0.1:9999",
            "--install-launchd",
            "--launch-agents-dir",
            str(launch_dir),
        ],
        ctx=ctx,
    )
    assert code == 0
    expected_label = plist_label("antigravity", 12)
    assert expected_label == "io.meiva.bridge.antigravity.12"
    plist_file = launch_dir / f"{expected_label}.plist"
    assert plist_file.is_file()
    loaded = _OBJ.validate_python(object_of(plistlib.loads, plist_file.read_bytes()))
    assert loaded["Label"] == expected_label
    assert loaded["RunAtLoad"] is True
    assert loaded["KeepAlive"] is True
    program_args = loaded["ProgramArguments"]
    assert isinstance(program_args, list)
    assert "--provider" in program_args
    assert "antigravity" in program_args
    assert "--session-id" in program_args
    assert "conv-xyz" in program_args
    assert "--from-end" not in program_args


def test_cli_from_end_flag_and_launchd_plist(tmp_path: Path) -> None:
    ns_default = build_parser().parse_args(
        [
            "--mcp-url",
            "https://meiva.example/mcp",
            "--session-id",
            "conv-1",
            "--state-dir",
            str(tmp_path / "state"),
        ]
    )
    assert object_of(getattr, ns_default, "from_end") is False

    ns_from_end = build_parser().parse_args(
        [
            "--mcp-url",
            "https://meiva.example/mcp",
            "--session-id",
            "conv-1",
            "--state-dir",
            str(tmp_path / "state"),
            "--from-end",
        ]
    )
    assert object_of(getattr, ns_from_end, "from_end") is True

    token_file = tmp_path / "token"
    _ = token_file.write_text(_MCP_TOKEN, encoding="utf-8")
    launch_dir = tmp_path / "LaunchAgents"
    ctx = BridgeCliContext(
        environ={},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
    )
    code = run_cli(
        [
            "--provider",
            "antigravity",
            "--mcp-url",
            "https://meiva.example/mcp",
            "--token-file",
            str(token_file),
            "--agent-alias",
            "15",
            "--session-id",
            "conv-xyz",
            "--state-dir",
            str(tmp_path / "state"),
            "--from-end",
            "--install-launchd",
            "--launch-agents-dir",
            str(launch_dir),
        ],
        ctx=ctx,
    )
    assert code == 0
    plist_file = launch_dir / f"{plist_label('antigravity', 15)}.plist"
    loaded = _OBJ.validate_python(object_of(plistlib.loads, plist_file.read_bytes()))
    program_args = loaded["ProgramArguments"]
    assert isinstance(program_args, list)
    assert "--from-end" in program_args


async def test_build_provider_adapter_discovers_daemon_hub_under_home_dir(tmp_path: Path) -> None:
    seen_methods: list[str] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            assert self.headers.get("x-codeium-csrf-token") == _CSRF_TOKEN
            method = self.path.rsplit("/", 1)[-1]
            seen_methods.append(method)
            if method == "GetWorkspaceInfos":
                body = json.dumps({"workspaceInfos": []}).encode("utf-8")
            elif method == "GetCascadeTrajectory":
                body = json.dumps(
                    {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "numTotalSteps": 1,
                        "trajectory": {"steps": []},
                    }
                ).encode("utf-8")
            else:
                self.send_response(404)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            _ = self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            del format, args

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        daemon_dir = tmp_path / ".gemini" / "antigravity" / "daemon"
        daemon_dir.mkdir(parents=True)
        _ = (daemon_dir / f"hub_{port}.json").write_text(
            json.dumps(
                {
                    "pid": os.getpid(),
                    "httpPort": port,
                    "httpsPort": port + 1,
                    "lsVersion": "2.41.1",
                    "csrfToken": _CSRF_TOKEN,
                }
            ),
            encoding="utf-8",
        )
        async with httpx.AsyncClient(trust_env=False) as http_client:
            adapter = build_provider_adapter(
                ProviderBuildOptions(
                    provider="antigravity",
                    make_uuid=lambda: "u-1",
                    http_client=http_client,
                    home_dir=tmp_path,
                )
            )
            state = await adapter.bind("conv-hub")
            assert state.session_id == "conv-hub"
            assert state.run_state == "RUN_STATE_IDLE"
    finally:
        httpd.shutdown()
        httpd.server_close()

    assert seen_methods == ["GetWorkspaceInfos", "GetCascadeTrajectory"]
