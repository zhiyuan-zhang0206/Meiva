from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace

import pytest

from base.api_contracts.agent_contract import Harness
from base.clock.tests.fakes import system_clock
from base.lm.harness.antigravity import AgySession, AntigravityConfig
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.claude import BridgeConfig
from base.lm.harness.claude.session import ClaudeSession
from base.lm.harness.codex import CodexConfig
from base.lm.harness.codex.session import CodexSession
from base.lm.harness.process import (
    ChildProbe,
    PsutilChildProbe,
    apply_process_oom_score_adj,
    clamp_oom_score_adj,
)
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.acp.transport import AcpTransport
from base.lm.harness.wiring import open_session

SLEEPER = Path(__file__).with_name("sleeper.py")


class _StaticProbe(ChildProbe):
    def __init__(self, tree: dict[int, str] | None = None) -> None:
        self._tree = dict(tree or {})

    def descendants(self, pid: int) -> dict[int, str]:
        del pid
        return dict(self._tree)

    def tool_processes(self, pid: int) -> dict[int, str]:
        del pid
        return {}

    def is_alive(self, pid: int) -> bool:
        del pid
        return False

    def started_at(self, pid: int) -> float | None:
        del pid
        return None

    def kill(self, pid: int, sig: int) -> None:
        del pid, sig


def test_clamp_oom_score_adj_bounds_to_non_privileged_kernel_range() -> None:
    assert clamp_oom_score_adj(-50) == 0
    assert clamp_oom_score_adj(0) == 0
    assert clamp_oom_score_adj(500) == 500
    assert clamp_oom_score_adj(800) == 800
    assert clamp_oom_score_adj(2500) == 1000


def test_apply_process_oom_score_adj_writes_root_and_early_descendants(tmp_path: Path) -> None:
    for pid in (4200, 4201, 4202):
        (tmp_path / str(pid)).mkdir()
    probe = _StaticProbe({4201: "helper", 4202: "worker"})

    applied = apply_process_oom_score_adj(4200, 500, proc_root=tmp_path, probe=probe)

    assert applied == 500
    assert (tmp_path / "4200" / "oom_score_adj").read_text(encoding="utf-8") == "500"
    assert (tmp_path / "4201" / "oom_score_adj").read_text(encoding="utf-8") == "500"
    assert (tmp_path / "4202" / "oom_score_adj").read_text(encoding="utf-8") == "500"


def test_apply_process_oom_score_adj_noop_when_disabled_or_no_procfs(tmp_path: Path) -> None:
    (tmp_path / "4300").mkdir()
    assert apply_process_oom_score_adj(4300, None, proc_root=tmp_path) is None
    assert apply_process_oom_score_adj(4300, 0, proc_root=tmp_path) is None
    assert apply_process_oom_score_adj(None, 500, proc_root=tmp_path) is None
    assert apply_process_oom_score_adj(1, 500, proc_root=tmp_path) is None
    assert not (tmp_path / "4300" / "oom_score_adj").exists()
    assert apply_process_oom_score_adj(999999, 800, proc_root=tmp_path / "missing") is None


def test_harness_configs_validate_oom_score_adj(tmp_path: Path) -> None:
    assert AntigravityConfig(cwd=tmp_path, oom_score_adj=500).oom_score_adj == 500
    assert CodexConfig(cwd=tmp_path, oom_score_adj=800).oom_score_adj == 800
    assert BridgeConfig(cwd=tmp_path, oom_score_adj=0).oom_score_adj == 0
    for invalid in (-1, 1001, True):
        with pytest.raises(ValueError, match="oom_score_adj"):
            _ = AntigravityConfig(cwd=tmp_path, oom_score_adj=invalid)
        with pytest.raises(ValueError, match="oom_score_adj"):
            _ = CodexConfig(cwd=tmp_path, oom_score_adj=invalid)
        with pytest.raises(ValueError, match="oom_score_adj"):
            _ = BridgeConfig(cwd=tmp_path, oom_score_adj=invalid)


def test_open_session_forwards_oom_score_adj_to_all_three_adapters(tmp_path: Path) -> None:
    registry = FileSessionRegistry(tmp_path / "sessions")
    clock = system_clock()
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    for name in ("claude", "codex", "agy"):
        script = fake_bin / name
        _ = script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        script.chmod(0o755)
    env = {"PATH": str(fake_bin), "HOME": str(tmp_path)}

    claude = open_session(
        Harness.CLAUDE_CODE,
        agent_id=1,
        cwd=tmp_path,
        registry=registry,
        environ=env,
        clock=clock,
        oom_score_adj=800,
    )
    codex = open_session(
        Harness.CODEX,
        agent_id=2,
        cwd=tmp_path,
        registry=registry,
        environ=env,
        clock=clock,
        oom_score_adj=500,
    )
    agy = open_session(
        Harness.ANTIGRAVITY,
        agent_id=3,
        cwd=tmp_path,
        registry=registry,
        environ=env,
        clock=clock,
        oom_score_adj=800,
    )

    assert isinstance(claude, ClaudeSession)
    assert claude.config.oom_score_adj == 800
    assert isinstance(codex, CodexSession)
    assert codex.config.oom_score_adj == 500
    assert isinstance(agy, AgySession)
    assert agy.config.oom_score_adj == 800


async def _wait_for_descendant(
    probe: PsutilChildProbe, root_pid: int, *, timeout: float = 5.0
) -> int:
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        descendants = probe.descendants(root_pid)
        if descendants:
            return next(iter(descendants))
        await asyncio.sleep(0.02)
    raise TimeoutError(f"timed out waiting for descendant of {root_pid}")


@pytest.mark.requires_host("linux")
async def test_acp_transport_raises_real_oom_score_adj_and_descendants_inherit(
    tmp_path: Path,
) -> None:
    parent_before = Path("/proc/self/oom_score_adj").read_text(encoding="utf-8").strip()
    probe = PsutilChildProbe()
    transport = AcpTransport(
        cwd=tmp_path,
        environ=os.environ,
        owner_uid=os.getuid(),
        process_marker=("MEIVA_TEST_OOM_GEN", "acp-oom-1"),
        clock=system_clock(),
        settle_seconds=2.0,
        request_seconds=2.0,
        harness="antigravity",
        executable_label="test-agy",
        oom_score_adj=500,
    )
    try:
        await transport.start(
            (sys.executable, str(SLEEPER), "with-child"),
            secrets=(),
            on_stderr=lambda _line: None,
        )
        assert transport.pid is not None
        assert (
            Path(f"/proc/{transport.pid}/oom_score_adj").read_text(encoding="utf-8").strip()
            == "500"
        )
        grand_pid = await _wait_for_descendant(probe, transport.pid)
        assert Path(f"/proc/{grand_pid}/oom_score_adj").read_text(encoding="utf-8").strip() == "500"
        assert Path("/proc/self/oom_score_adj").read_text(encoding="utf-8").strip() == parent_before
    finally:
        await transport.close(broken=True)
    assert transport.close_isolated is True


@pytest.mark.requires_host("linux")
async def test_claude_session_raises_real_cli_pid_oom_score_adj(tmp_path: Path) -> None:
    proc = await asyncio.create_subprocess_exec(sys.executable, str(SLEEPER), "sleep")

    class _FakeClaudeClient:
        def __init__(self) -> None:
            self._transport = SimpleNamespace(_process=proc)

        async def connect(self) -> None:
            return None

        async def disconnect(self) -> None:
            if proc.returncode is None:
                proc.terminate()
                _ = await proc.wait()

        async def query(self, prompt: str | AsyncIterator[dict[str, object]]) -> None:
            del prompt

        async def interrupt(self) -> None:
            return None

        async def stop_task(self, task_id: str) -> None:
            del task_id

        async def receive_messages(self) -> AsyncIterator[object]:
            await asyncio.sleep(30)
            if proc.returncode is not None:
                yield None

    @dataclass
    class _FakeOptions:
        system_prompt: object = None
        model: str = ""
        cwd: str = ""
        tools: list[str] | None = None
        permission_mode: str = ""
        include_partial_messages: bool = False
        max_buffer_size: int = 0
        env: dict[str, str] = field(default_factory=dict)
        resume: str | None = None
        extra_args: dict[str, object] = field(default_factory=dict)
        thinking: object = None
        effort: str | None = None
        cli_path: str | None = None
        stderr: object = None

    class _FakeSdk:
        @property
        def ClaudeAgentOptions(self) -> type[_FakeOptions]:  # noqa: N802
            return _FakeOptions

        @property
        def ClaudeSDKClient(self) -> Callable[..., _FakeClaudeClient]:  # noqa: N802
            def _make(*, options: object) -> _FakeClaudeClient:
                del options
                return _FakeClaudeClient()

            return _make

    session = ClaudeSession(
        BridgeConfig(cwd=tmp_path, oom_score_adj=500),
        environ={"HOME": str(tmp_path)},
        binding=SessionBinding(
            agent_id=9296,
            registry=FileSessionRegistry(tmp_path / "sessions"),
        ),
        sdk=_FakeSdk(),
        clock=system_clock(),
    )
    try:
        await session.start()
        assert session.cli_pid == proc.pid
        assert Path(f"/proc/{proc.pid}/oom_score_adj").read_text(encoding="utf-8").strip() == "500"
    finally:
        await session.close()
    assert proc.returncode is not None
