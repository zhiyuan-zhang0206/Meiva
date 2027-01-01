from __future__ import annotations

import asyncio
import json
import os
import sys
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import psutil
import pytest

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.lm.harness.antigravity.config import (
    ANTIGRAVITY_UNCONDITIONAL_EFFORT_LEVELS,
    AntigravityConfig,
    antigravity_usage_command,
    resolve_antigravity_cli_model,
    split_antigravity_model_effort,
)
from base.lm.harness.antigravity.mcp_config import session_gemini_dir
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.process import PsutilChildProbe
from base.lm.harness.session.acp.transport import (
    MAX_FRAME_BYTES,
    AcpRequestError,
    StdioMcpServer,
    StdioMcpToolScope,
)
from base.lm.harness.session.failure import HarnessConfigurationError
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records

FAKE_CLI = Path(__file__).resolve().parent.parent / "fake_agy.py"


def _transport(
    config: AntigravityConfig, *, max_frame_bytes: int = MAX_FRAME_BYTES
) -> AgyTransport:
    return AgyTransport(
        config,
        environ={"HOME": str(config.cwd)},
        owner_uid=os.getuid(),
        generation_id=uuid4().hex,
        clock=system_clock(),
        max_frame_bytes=max_frame_bytes,
    )


def test_argv_selects_acp_and_preserves_permission_policy(tmp_path: Path) -> None:
    default = AntigravityConfig(cwd=tmp_path)
    assert default.command() == ("agy", "acp")
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=("fake",),
        skip_permissions=True,
        extra_args=("--stdio",),
    )
    assert config.command() == ("fake", "acp", "--dangerously-skip-permissions", "--stdio")


@pytest.mark.parametrize(
    "flag", ["--test-legacy", "--test-agy-version=1.5.14", "--test-agy-version=1.6.1"]
)
async def test_startup_rejects_earlier_cli_that_preempts_steer(tmp_path: Path, flag: str) -> None:
    transport = _transport(
        AntigravityConfig(
            cwd=tmp_path, executable=(sys.executable, str(FAKE_CLI)), extra_args=(flag,)
        )
    )
    await transport.start()
    try:
        with pytest.raises(RuntimeError, match=r"lossless ACP steering requires agy 1\.6\.2"):
            _ = await transport.open_session(resume=None)
    finally:
        await transport.close()


def test_usage_command_uses_native_subcommand_with_leading_log_file(tmp_path: Path) -> None:
    exe, log = tmp_path / "agy", tmp_path / "agy-usage.log"
    assert antigravity_usage_command(exe) == (str(exe), "usage", "--output-format", "json")
    assert antigravity_usage_command(exe, log_file=log) == (
        str(exe),
        "--log-file",
        str(log),
        "usage",
        "--output-format",
        "json",
    )


def test_cli_model_effort_levels_cover_none_and_max() -> None:
    for level in ("none", "low", "medium", "high", "xhigh", "max"):
        assert (
            resolve_antigravity_cli_model(f"gemini-4-neon-{level}", "medium")
            == "gemini-4-neon-medium"
        )
    assert resolve_antigravity_cli_model("gemini-4-neon", "none") == "gemini-4-neon-none"
    assert resolve_antigravity_cli_model("gemini-4-neon", "max") == "gemini-4-neon-max"
    assert {"none", "max"}.isdisjoint(ANTIGRAVITY_UNCONDITIONAL_EFFORT_LEVELS)
    assert split_antigravity_model_effort("qwen3.8-max") == ("qwen3.8-max", None)


async def test_open_session_with_mcp_scopes_uses_default_lazy_loading(tmp_path: Path) -> None:
    server = StdioMcpServer(name="chrome", command=Path(sys.executable), args=("-c", "pass"))
    scopes = (
        StdioMcpToolScope(server, "mcp_chrome", (), lambda _p, _s: False),
        StdioMcpToolScope(server, "mcp_chrome_alt", (), lambda _p, _s: False),
    )
    transport = AgyTransport(
        AntigravityConfig(cwd=tmp_path, executable=(sys.executable, str(FAKE_CLI))),
        environ={"HOME": str(tmp_path)},
        owner_uid=os.getuid(),
        generation_id=uuid4().hex,
        clock=system_clock(),
        mcp_scopes=scopes,
    )
    await transport.start()
    try:
        with pytest.raises(ValueError, match="owns the session server list"):
            _ = await transport.open_session(resume=None, mcp_servers=(server,))
        assert await transport.open_session(resume=None) == "conv-acp"
    finally:
        await transport.close()
    frames: list[dict[str, object]] = []
    for line in (tmp_path / "frames.jsonl").read_text().splitlines():
        parsed = object_of(json.loads, line)
        assert is_object_dict(parsed)
        frames.append(parsed)
    [open_frame] = [frame for frame in frames if frame.get("method") == "session/new"]
    params = open_frame["params"]
    assert is_object_dict(params)
    servers = params["mcpServers"]
    assert is_object_list(servers)
    names: list[object] = []
    for entry in servers:
        assert is_object_dict(entry)
        names.append(entry["name"])
    assert names == ["chrome"]
    assert "_meta" not in params


@pytest.mark.parametrize("resume", [None, "conv-acp"])
async def test_agy_launch_isolates_bridge_config_and_mounts_desktop_tools(
    tmp_path: Path,
    resume: str | None,
) -> None:
    config = tmp_path / ".gemini" / "config"
    config.mkdir(parents=True)
    native = config / "mcp_config.json"
    bridge = "http://localhost:8280/mcp/local"
    _ = native.write_text(json.dumps({"mcpServers": {"user-alias": {"serverUrl": bridge}}}))
    scopes = tuple(
        StdioMcpToolScope(
            StdioMcpServer(name, Path(sys.executable)), name, (), lambda _p, _s: False
        )
        for name in ("chrome", "computer_use")
    )
    transport = AgyTransport(
        AntigravityConfig(
            cwd=tmp_path,
            executable=(sys.executable, str(FAKE_CLI)),
        ),
        environ={"HOME": str(tmp_path)},
        owner_uid=os.getuid(),
        generation_id=uuid4().hex,
        clock=system_clock(),
        mcp_scopes=scopes,
        gemini_dir=partial(
            session_gemini_dir, tmp_path, (bridge,), partial(TemporaryDirectory, dir=tmp_path)
        ),
    )
    await transport.start()
    try:
        pid = transport.pid
        assert pid is not None
        argv = psutil.Process(pid).cmdline()
        projection = Path(argv[argv.index("--gemini-dir") + 1])
        projected = (projection / "config" / native.name).read_text()
        assert object_of(json.loads, projected) == {"mcpServers": {}}
        assert "user-alias" in native.read_text()
        assert await transport.open_session(resume=resume) == "conv-acp"
    finally:
        await transport.close()
    assert not projection.exists()
    mode = "session/load" if resume is not None else "session/new"
    frames = [
        item
        for line in (tmp_path / "frames.jsonl").read_text().splitlines()
        if is_object_dict(item := object_of(json.loads, line)) and item.get("method") == mode
    ]
    [frame] = frames
    assert is_object_dict(params := frame["params"])
    assert is_object_list(servers := params["mcpServers"])
    assert {item["name"] for item in servers if is_object_dict(item)} == {"chrome", "computer_use"}


async def test_cli_that_cannot_start_acp_reports_version_exit_and_stderr(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-no-acp",),
    )
    transport = _transport(config)
    await transport.start(agent_id=456)
    try:
        with pytest.raises(
            RuntimeError, match=r"(?s)requires agy 1\.6\.2.*exit=2.*unknown command acp"
        ):
            _ = await transport.open_session(resume=None)
    finally:
        await transport.close()
    extras = loguru_records.extras(level="INFO", message="antigravity stderr: unknown command acp")
    assert [extra["agent_id"] for extra in extras] == [456]


async def test_refused_model_is_a_configuration_error(tmp_path: Path) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        model="gemini-3.8-flash-medium",
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-unknown-model",),
    )
    transport = _transport(config)
    await transport.start()
    try:
        with pytest.raises(
            HarnessConfigurationError,
            match=r"agy refused model 'gemini-3\.8-flash-medium'.*Unknown model ID",
        ):
            _ = await transport.open_session(resume=None)
    finally:
        await transport.close()


async def test_other_set_model_failure_is_not_a_configuration_error(tmp_path: Path) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-set-model-internal-error",),
    )
    transport = _transport(config)
    await transport.start()
    try:
        with pytest.raises(AcpRequestError) as raised:
            _ = await transport.open_session(resume=None)
        assert raised.value.code == -32603
    finally:
        await transport.close()


async def test_loading_a_session_agy_does_not_hold_is_a_refused_open(tmp_path: Path) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-missing-session",),
    )
    transport = _transport(config)
    await transport.start()
    try:
        with pytest.raises(HarnessConfigurationError, match="Session not found"):
            _ = await transport.open_session(resume="conv-gone")
    finally:
        await transport.close()


async def test_acp_child_receives_closed_cli_environment(
    tmp_path: Path, loguru_records: LogRecords
) -> None:
    home = tmp_path.resolve()
    proxy = "http://fixture.invalid:8443"
    environment = process_environment(
        ProcessKind.EXTERNAL_CLI,
        environ={
            "HOME": "/ambient-home",
            "GEMINI_API_KEY": "ambient",
            "GOOGLE_APPLICATION_CREDENTIALS": "/ambient-credentials",
            "HTTPS_PROXY": proxy,
        },
        homes=ProcessHomes(home, home / "host", home / "meiva"),
        harness="antigravity",
    )
    transport = AgyTransport(
        AntigravityConfig(
            cwd=home, executable=(sys.executable, str(FAKE_CLI)), extra_args=("--test-env",)
        ),
        environ=environment,
        owner_uid=os.getuid(),
        generation_id=uuid4().hex,
        clock=system_clock(),
    )
    try:
        await transport.start(agent_id=456)
        with pytest.raises(RuntimeError, match="requires agy"):
            _ = await transport.open_session(resume=None)
    finally:
        await transport.close()
    [line] = [
        message.removeprefix("antigravity stderr: ")
        for message in loguru_records.messages()
        if message.startswith("antigravity stderr: {")
    ]
    observed = object_of(json.loads, line)
    assert is_object_dict(observed)
    assert observed["HOME"] == str(home)
    assert observed["HTTPS_PROXY"] == proxy
    assert "GEMINI_API_KEY" not in observed
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in observed
    assert "PYTEST_CURRENT_TEST" not in observed


@pytest.mark.parametrize("overflow", [False, True])
async def test_stdout_assembles_large_and_unterminated_frames(
    tmp_path: Path, overflow: bool
) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-large-frames",),
    )
    transport = _transport(config, max_frame_bytes=4096 if overflow else 12 * 1024**2)
    await transport.start()
    try:
        assert await transport.open_session(resume=None) == "conv-frames"
        async with asyncio.timeout(5):
            frames = [frame async for frame in transport.acp.events()]
        if overflow:
            assert frames == []
            assert any("stream line exceeded" in line for line in transport.acp.stderr_tail)
        else:
            assert frames == [
                {"jsonrpc": "2.0", "method": "test/blob", "params": ["x" * (10 * 1024**2)]},
                {"jsonrpc": "2.0", "method": "test/tail", "params": ["end"]},
            ]
    finally:
        await transport.close()


async def test_close_recovers_an_unsampled_child_that_created_its_own_session(
    tmp_path: Path,
) -> None:
    config = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(FAKE_CLI)),
        extra_args=("--test-child",),
        cancel_settle_seconds=0.5,
    )
    transport = _transport(config)
    await transport.start()
    unrelated = await asyncio.create_subprocess_exec(
        "/bin/sleep",
        "120",
        env={"HOME": str(tmp_path)},
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert await transport.open_session(resume=None) == "conv-acp"
        transport.acp.prompt(
            transport.acp.next_request_id(),
            [{"type": "text", "text": "eof"}],
            before_write=lambda: None,
        )
        async with asyncio.timeout(3):
            while transport.returncode is None:
                await asyncio.sleep(0.005)
        assert transport.returncode == 0
        pid = int((tmp_path / "child.pid").read_text())
        probe = PsutilChildProbe()
        assert probe.is_alive(pid)
        await transport.close(broken=True)
        assert not probe.is_alive(pid)
        assert probe.is_alive(unrelated.pid)
    finally:
        if unrelated.returncode is None:
            unrelated.kill()
        _ = await unrelated.wait()
        await transport.close(broken=True)
