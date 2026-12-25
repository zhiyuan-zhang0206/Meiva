from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from base.clock.tests.fakes import system_clock
from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.lm.harness.antigravity.config import AntigravityConfig, require_fork_support
from base.lm.harness.antigravity.session import AgySession
from base.lm.harness.antigravity.tests.fake_wire import transcript_file
from base.lm.harness.antigravity.transport import AgyTransport
from base.lm.harness.base_session import SessionBinding
from base.lm.harness.session.failure import HarnessConfigurationError


def _make_session(tmp_path: Path, *extra_args: str, require_attribution: bool = True) -> AgySession:
    fake = Path(__file__).with_name("fake_agy.py")
    worktree_root = Path(__file__).resolve().parents[5]
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "PYTHONPATH": str(worktree_root),
    }
    cfg = AntigravityConfig(
        cwd=tmp_path,
        executable=(sys.executable, str(fake)),
        extra_args=extra_args,
        require_output_attribution=require_attribution,
    )
    return AgySession(
        cfg,
        environ=env,
        binding=SessionBinding(),
        clock=system_clock(),
        home=tmp_path,
        transport_factory=lambda: AgyTransport(
            cfg,
            environ=env,
            owner_uid=os.getuid(),
            generation_id="gen-fork",
            clock=system_clock(),
        ),
    )


def test_require_fork_support_checks_version_and_capability() -> None:
    assert (
        require_fork_support(
            {
                "agentInfo": {"version": "1.6.4"},
                "agentCapabilities": {"sessionCapabilities": {"fork": {}}},
            }
        )
        == "1.6.4"
    )
    with pytest.raises(RuntimeError, match=r"1\.5\.23"):
        _ = require_fork_support(
            {
                "agentInfo": {"version": "1.5.22"},
                "agentCapabilities": {"sessionCapabilities": {"fork": {}}},
            }
        )
    with pytest.raises(RuntimeError, match=r"sessionCapabilities\.fork"):
        _ = require_fork_support(
            {"agentInfo": {"version": "1.6.4"}, "agentCapabilities": {"sessionCapabilities": {}}}
        )


def test_agy_session_forks_via_acp_session_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    src_transcript = transcript_file(tmp_path, "conv-source")
    src_transcript.parent.mkdir(parents=True, exist_ok=True)
    _ = src_transcript.write_text(
        json.dumps({"type": "USER_INPUT", "status": "DONE", "content": "prior turn"}) + "\n"
    )

    async def run() -> None:
        session = _make_session(tmp_path, "--test-agy-version=1.6.4", "--test-fork-cap")
        await session.start(fork_from="conv-source")
        try:
            assert session.session_id == "conv-forked"
            frames: list[dict[str, object]] = []
            for line in (tmp_path / "frames.jsonl").read_text().splitlines():
                if not line.strip():
                    continue
                parsed = object_of(json.loads, line)
                assert is_object_dict(parsed)
                frames.append(parsed)
            fork_frames = [f for f in frames if f.get("method") == "session/fork"]
            assert len(fork_frames) == 1
            params = fork_frames[0]["params"]
            assert is_object_dict(params)
            assert params["sessionId"] == "conv-source"
            assert params["cwd"] == str(tmp_path)
        finally:
            await session.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("flag", "exc_type", "pattern"),
    [
        ("--test-fork-same-id", RuntimeError, "source ACP session"),
        ("--test-fork-empty-id", RuntimeError, "unexpected ACP session id"),
        ("--test-fork-not-found", HarnessConfigurationError, "cannot fork the session"),
    ],
)
def test_agy_session_fork_rejects_invalid_provider_responses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
    exc_type: type[Exception],
    pattern: str,
) -> None:
    monkeypatch.chdir(tmp_path)

    async def run() -> None:
        session = _make_session(tmp_path, "--test-agy-version=1.6.4", "--test-fork-cap", flag)
        with pytest.raises(exc_type, match=pattern):
            await session.start(fork_from="conv-source")
        await session.close()

    asyncio.run(run())


def test_agy_session_fork_rejects_missing_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)

    async def run() -> None:
        session = _make_session(tmp_path, "--test-agy-version=1.6.4")
        with pytest.raises(RuntimeError, match=r"sessionCapabilities\.fork"):
            await session.start(fork_from="conv-source")
        await session.close()

    asyncio.run(run())
