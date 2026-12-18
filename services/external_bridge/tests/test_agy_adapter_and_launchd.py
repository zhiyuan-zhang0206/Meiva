from __future__ import annotations

import hashlib
import http.server
import json
import logging
import os
import plistlib
import threading
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.rpc import (
    DISCOVERY_RETRY_SECONDS,
    AntigravityServer,
    HttpAgyConversationPort,
)
from base.lm.harness.session.transcript import RawRow
from base.lm.harness.session.transcript.entries import Anomaly, AnomalyKind, Reasoning, ToolCall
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
)

_CSRF_TOKEN = "csrf-" + hashlib.sha256(b"csrf-fixture").hexdigest()[:16]
_MCP_TOKEN = "tok-" + hashlib.sha256(b"mcp-fixture").hexdigest()
_OBJ = TypeAdapter(dict[str, object])
_STRS = TypeAdapter(list[str])


def _deployed_host(home: Path) -> Path:
    host_home = home / ".meiva" / "host"
    entry = host_home / "bin" / "node_entry.py"
    entry.parent.mkdir(parents=True)
    _ = entry.write_text("", encoding="utf-8")
    return host_home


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
            return httpx.Response(200, json={"result": {"stepIndex": 3}})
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
        assert receipt.rpc_result == {"result": {"stepIndex": 3}}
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
    _, bad = adapter.parse_transcript_rows([RawRow(100, 110, None, "not_json")], next_cursor)
    assert len(bad) == 1
    assert isinstance(bad[0], Anomaly)
    assert (bad[0].key, bad[0].anomaly, bad[0].detail) == (
        "agy:100:bad",
        AnomalyKind.BAD_ROW,
        "not_json",
    )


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
    expected_logs_dir = (
        tmp_path / ".gemini" / "antigravity" / "brain" / "conv-abc" / ".system_generated" / "logs"
    )
    assert resolved == expected_logs_dir / "transcript_full.jsonl"

    expected_logs_dir.mkdir(parents=True)
    _ = (expected_logs_dir / "transcript.jsonl").write_text("", encoding="utf-8")
    assert default_transcript_path("antigravity", "conv-abc", home_dir=tmp_path) == (
        expected_logs_dir / "transcript_full.jsonl"
    )

    custom_app = tmp_path / "custom-agy"
    assert default_transcript_path("antigravity", "conv-abc", app_data_dir=custom_app) == (
        custom_app / "brain" / "conv-abc" / ".system_generated" / "logs" / "transcript_full.jsonl"
    )


_IDLE_TRAJECTORY: dict[str, object] = {
    "status": "CASCADE_RUN_STATUS_IDLE",
    "numTotalSteps": 1,
    "trajectory": {"steps": []},
}
_APP_CLOSED = "No running Antigravity language_server with an HTTP Connect endpoint was found"


def _discovery(found: list[AntigravityServer | None]) -> Callable[[float], AntigravityServer]:
    def discover(timeout: float) -> AntigravityServer:
        del timeout
        server = found.pop(0)
        if server is None:
            raise RuntimeError(_APP_CLOSED)
        return server

    return discover


async def test_agy_port_waits_for_a_closed_app_instead_of_failing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = AntigravityServer(address="127.0.0.1:7001", csrf_token=_CSRF_TOKEN)
    delays: list[float] = []

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    caplog.set_level(logging.INFO, logger="base.lm.harness.antigravity.rpc")
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=_IDLE_TRAJECTORY))
    async with httpx.AsyncClient(transport=transport) as client:
        port = HttpAgyConversationPort(
            http_client=client, discover_server=_discovery([None, None, server]), sleep=sleep
        )
        state = await AntigravityRuntimeAdapter(port=port, make_uuid=lambda: "u-1").bind("c-1")

    assert state.run_state == "RUN_STATE_IDLE"
    assert delays == [DISCOVERY_RETRY_SECONDS, DISCOVERY_RETRY_SECONDS]
    messages = [record.getMessage() for record in caplog.records]
    assert [m for m in messages if "waiting for the Antigravity app" in m] == [
        f"{_APP_CLOSED}; waiting for the Antigravity app (retrying every 30s)"
    ]
    assert [m for m in messages if m.startswith("Connected")] == [
        "Connected to the Antigravity language_server at 127.0.0.1:7001"
    ]


async def test_agy_port_waits_again_when_the_app_quits_and_follows_its_new_port() -> None:
    before = AntigravityServer(address="127.0.0.1:7001", csrf_token=_CSRF_TOKEN)
    after = AntigravityServer(address="127.0.0.1:7002", csrf_token=_CSRF_TOKEN)
    ports: list[int | None] = []
    delays: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        ports.append(request.url.port)
        if request.url.port == 7001 and len(ports) > 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json=_IDLE_TRAJECTORY)

    async def sleep(seconds: float) -> None:
        delays.append(seconds)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        port = HttpAgyConversationPort(
            http_client=client, discover_server=_discovery([before, None, after]), sleep=sleep
        )
        _ = await port.get_conversation("c-1")
        state = await port.get_conversation("c-1")

    assert state.running is False
    assert ports == [7001, 7001, 7002]
    assert delays == [DISCOVERY_RETRY_SECONDS]


@pytest.mark.parametrize("failure", [httpx.ConnectError, httpx.ConnectTimeout])
async def test_agy_send_follows_reopened_app_after_connection_failure(
    failure: type[httpx.RequestError],
) -> None:
    before = AntigravityServer(address="127.0.0.1:7001", csrf_token=_CSRF_TOKEN)
    after = AntigravityServer(address="127.0.0.1:7002", csrf_token=_CSRF_TOKEN)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.port == 7001:
            raise failure("failed to connect", request=request)
        return httpx.Response(200, json={"stepIndex": 17})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        port = HttpAgyConversationPort(
            http_client=client, discover_server=_discovery([before, after])
        )
        assert await port.send_user_message("c-1", "hello", client_message_id="m-1") == {
            "stepIndex": 17
        }

    assert [request.url.port for request in requests] == [7001, 7002]
    assert requests[0].content == requests[1].content


@pytest.mark.parametrize(
    "failure",
    [httpx.ReadError, httpx.ReadTimeout, httpx.WriteError, None],
)
async def test_agy_send_does_not_retry_after_possible_submission(
    failure: type[httpx.RequestError] | None,
) -> None:
    server = AntigravityServer(address="127.0.0.1:7001", csrf_token=_CSRF_TOKEN)
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if failure is not None:
            raise failure("request may have been submitted", request=request)
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        port = HttpAgyConversationPort(http_client=client, discover_server=_discovery([server]))
        with pytest.raises(RuntimeError, match="SendUserCascadeMessage HTTP request failed"):
            _ = await port.send_user_message("c-1", "hello", client_message_id="m-1")

    assert len(requests) == 1


def test_launchd_cli_generation(tmp_path: Path) -> None:
    host_home = _deployed_host(tmp_path)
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
    interpreter, entry, *program_args = _STRS.validate_python(loaded["ProgramArguments"])
    assert (interpreter, entry) == (ctx.python_executable, str(host_home / "bin" / "node_entry.py"))
    assert program_args[:5] == [
        "--home",
        str(host_home),
        "--module",
        "services.external_bridge",
        "--",
    ]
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

    _ = _deployed_host(tmp_path)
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


def test_launchd_cli_preserves_agent_uuid_label_from_end_and_env(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host_home = _deployed_host(tmp_path)
    token_file = tmp_path / "token"
    _ = token_file.write_text(_MCP_TOKEN, encoding="utf-8")
    launch_dir = tmp_path / "LaunchAgents"
    ctx = BridgeCliContext(
        environ={"PYTHONPATH": "/Users/x/checkout"},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
        uid=501,
    )
    code = run_cli(
        [
            "--provider",
            "antigravity",
            "--mcp-url",
            "https://meiva.example/mcp",
            "--token-file",
            str(token_file),
            "--agent-uuid",
            "0190a000-0000-7000-8000-000000000018",
            "--label",
            "AGY #18",
            "--session-id",
            "conv-18",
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
    out = capsys.readouterr().out
    expected_label = plist_label("antigravity", "0190a000-0000-7000-8000-000000000018")
    plist_file = launch_dir / f"{expected_label}.plist"
    assert f"launchctl bootout gui/501/{expected_label}" in out
    assert f"launchctl bootstrap gui/501 {plist_file}" in out
    assert f"launchctl kickstart -k gui/501/{expected_label}" in out

    loaded = _OBJ.validate_python(object_of(plistlib.loads, plist_file.read_bytes()))
    program_args = _STRS.validate_python(loaded["ProgramArguments"])
    assert (
        program_args[program_args.index("--agent-uuid") + 1]
        == "0190a000-0000-7000-8000-000000000018"
    )
    assert program_args[program_args.index("--label") + 1] == "AGY #18"
    assert "--from-end" in program_args
    assert loaded["WorkingDirectory"] == str(host_home)
    assert loaded["EnvironmentVariables"] == {"PYTHONUNBUFFERED": "1"}


def test_launchd_cli_refuses_a_machine_without_a_deployed_host(tmp_path: Path) -> None:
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
    with pytest.raises(ValueError, match="deploy a Meiva host on this machine first"):
        _ = run_cli(
            [
                "--mcp-url",
                "https://meiva.example/mcp",
                "--token-file",
                str(token_file),
                "--session-id",
                "conv-custom",
                "--state-dir",
                str(tmp_path / "state"),
                "--install-launchd",
                "--launch-agents-dir",
                str(launch_dir),
            ],
            ctx=ctx,
        )
    assert not launch_dir.exists()


def test_launchd_cli_load_flag_bootouts_bootstraps_and_kickstarts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _ = _deployed_host(tmp_path)
    token_file = tmp_path / "token"
    _ = token_file.write_text(_MCP_TOKEN, encoding="utf-8")
    launch_dir = tmp_path / "LaunchAgents"
    seen_commands: list[list[str]] = []

    def fake_run(argv: Sequence[str]) -> tuple[int, str, str]:
        cmd = list(argv)
        seen_commands.append(cmd)
        if cmd[1] == "bootout":
            return 3, "", "No such process"
        return 0, "", ""

    ctx = BridgeCliContext(
        environ={},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
        uid=501,
        run_command=fake_run,
    )
    base_args = [
        "--mcp-url",
        "https://meiva.example/mcp",
        "--token-file",
        str(token_file),
        "--agent-alias",
        "18",
        "--session-id",
        "conv-18",
        "--state-dir",
        str(tmp_path / "state"),
        "--launch-agents-dir",
        str(launch_dir),
    ]
    code = run_cli([*base_args, "--install-launchd", "--load"], ctx=ctx)
    assert code == 0
    label = plist_label("antigravity", 18)
    plist_file = launch_dir / f"{label}.plist"
    assert seen_commands == [
        ["launchctl", "bootout", f"gui/501/{label}"],
        ["launchctl", "bootstrap", "gui/501", str(plist_file)],
        ["launchctl", "kickstart", "-k", f"gui/501/{label}"],
    ]
    assert f"Installed and loaded LaunchAgent {label} (gui/501/{label})" in capsys.readouterr().out

    with pytest.raises(ValueError, match="--load requires --install-launchd"):
        _ = run_cli([*base_args, "--load"], ctx=ctx)

    def fail_bootstrap(argv: Sequence[str]) -> tuple[int, str, str]:
        if argv[1] == "bootstrap":
            return 5, "", "Bootstrap failed: 5: Input/output error"
        return 0, "", ""

    ctx_fail = BridgeCliContext(
        environ={},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
        uid=501,
        run_command=fail_bootstrap,
    )
    with pytest.raises(RuntimeError, match="launchctl bootstrap gui/501"):
        _ = run_cli([*base_args, "--install-launchd", "--load"], ctx=ctx_fail)

    ctx_no_runner = BridgeCliContext(
        environ={},
        home_dir=tmp_path,
        python_executable="/usr/bin/python3",
        clock=lambda: datetime(2026, 12, 15, 10, 0, tzinfo=UTC),
        make_uuid=lambda: "u-1",
    )
    with pytest.raises(RuntimeError, match="--load requires uid and run_command"):
        _ = run_cli([*base_args, "--install-launchd", "--load"], ctx=ctx_no_runner)
