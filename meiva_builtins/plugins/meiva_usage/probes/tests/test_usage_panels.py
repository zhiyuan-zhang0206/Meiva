from __future__ import annotations

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from shlex import quote

import pytest

from base.host.tests.short_tmp import short_tmp as short_tmp
from base.native_process.os_platform import file_lock
from base.sessions.pty.screen import PtyScreen
from meiva_builtins.plugins.meiva_usage.probes import antigravity, claude, terminal
from meiva_builtins.plugins.meiva_usage.types import UsageProbeError

_CHILD = Path(__file__).with_name("child_usage_cli.py")
_CAPTURED_AT = datetime(2026, 12, 1, 6, 0, tzinfo=UTC)


def _render_fixture(name: str) -> str:
    fixture = Path(__file__).with_name("fixtures") / f"{name}-usage.ansi"
    screen = PtyScreen(cols=132, rows=50)
    data = fixture.read_bytes().replace(b"\n", b"\r\n")
    screen.feed(data)
    return screen.render(scrollback=False)


def test_antigravity_renders_two_groups_and_disabled_window() -> None:
    groups = antigravity.parse_usage_panel(_render_fixture("agy"), _CAPTURED_AT)
    assert groups is not None
    gemini = groups["GEMINI MODELS"]
    assert gemini.session is not None and gemini.weekly is not None
    assert gemini.session.used_percent == pytest.approx(26.25)
    assert gemini.weekly.used_percent == pytest.approx(80.04)
    assert gemini.session.resets_at == _CAPTURED_AT + timedelta(hours=1)
    assert gemini.weekly.resets_at == _CAPTURED_AT + timedelta(days=2, hours=1, minutes=2)
    claude_gpt = groups["CLAUDE AND GPT MODELS"]
    assert claude_gpt.session is None
    assert claude_gpt.weekly is not None and claude_gpt.weekly.used_percent == 100


def test_claude_renders_weekly_with_timezone_and_ignores_fable() -> None:
    windows = claude.parse_usage_panel(_render_fixture("claude"), _CAPTURED_AT)
    assert windows is not None and windows.weekly is not None
    assert windows.weekly.used_percent == 13
    assert windows.weekly.resets_at == datetime(2026, 12, 7, 14, tzinfo=UTC)
    assert windows.session is None


def test_claude_oauth_probe_reads_weekly_only_panel(short_tmp: Path) -> None:
    binary = short_tmp / "claude"
    binary.write_text(
        f"#!/bin/sh\nexec {quote(sys.executable)} {quote(str(_CHILD))} claude-oauth\n"
    )
    binary.chmod(0o700)

    now = datetime(2026, 12, 12, 7, tzinfo=UTC)
    windows = terminal.capture_usage_panel(
        ("claude", "--no-chrome", "--strict-mcp-config", "--setting-sources", "", "--tools", ""),
        user_home=short_tmp,
        environ={
            "PATH": str(short_tmp),
            "CLAUDE_CODE_OAUTH_TOKEN": "fixture",
            "ANTHROPIC_API_KEY": "must-not-be-forwarded",
        },
        parse=lambda text: claude.parse_usage_panel(text, now),
    )

    assert windows.session is None
    assert windows.weekly is not None
    assert windows.weekly.used_percent == 95
    assert windows.weekly.resets_at == datetime(2026, 12, 14, 14, tzinfo=UTC)


def test_claude_weekly_only_panel_waits_for_reset_without_close_hint() -> None:
    visible = "Settings Status Config Usage Stats\nCurrent week (all models)\n95% used\n"
    assert claude.parse_usage_panel(visible, _CAPTURED_AT) is None


def test_claude_parses_session_only_when_panel_provides_it() -> None:
    text = _render_fixture("claude").replace(
        "  Current week (all models)",
        "  Current session\n  20% used\n  Resets 4:30pm (Asia/Shanghai)\n  Current week (all models)",
    )
    windows = claude.parse_usage_panel(text, _CAPTURED_AT)
    assert windows is not None and windows.session is not None
    assert windows.session.used_percent == 20
    assert windows.session.resets_at == datetime(2026, 12, 1, 8, 30, tzinfo=UTC)


def test_official_cli_not_signed_in(tmp_path: Path) -> None:
    command = (sys.executable, str(_CHILD), "signed-out")
    with pytest.raises(UsageProbeError, match="requires sign-in"):
        terminal.capture_usage_panel(
            command, user_home=tmp_path, environ={}, parse=lambda _: None, timeout_s=2
        )


def test_usage_collection_already_running(tmp_path: Path) -> None:
    command = (sys.executable, str(_CHILD), "unexpected")
    lock = tmp_path / ".cache" / "meiva" / f"usage-{Path(sys.executable).name}.lock"
    with file_lock(lock, timeout_s=0), pytest.raises(UsageProbeError, match="already running"):
        terminal.capture_usage_panel(command, user_home=tmp_path, environ={}, parse=lambda _: None)


@pytest.mark.parametrize("mode", ["hang", "orphan"])
def test_timed_out_process_group_releases_child_lock(tmp_path: Path, mode: str) -> None:
    lock = tmp_path / "descendant.lock"
    with pytest.raises(UsageProbeError, match="timed out"):
        terminal.capture_usage_panel(
            (sys.executable, str(_CHILD), mode, str(lock)),
            user_home=tmp_path,
            environ={},
            parse=lambda _: None,
            timeout_s=2,
        )
    assert lock.exists()
    with file_lock(lock, timeout_s=0):
        pass


def test_usage_capture_confirms_its_workspace_and_submits_only_usage(short_tmp: Path) -> None:
    marker = "fixture quota panel ready"
    result = terminal.capture_usage_panel(
        (sys.executable, str(_CHILD), "interactive"),
        user_home=short_tmp,
        environ={"CLAUDE_CODE_OAUTH_TOKEN": "fixture"},
        parse=lambda screen: marker if marker in screen else None,
        timeout_s=4,
    )
    assert result == marker


@pytest.mark.requires_host("darwin")
def test_usage_capture_reaps_cli_that_writes_to_pty_on_sigterm(tmp_path: Path) -> None:
    exit_marker = tmp_path / "terminal-restored"
    marker = "fixture quota panel ready"
    result = terminal.capture_usage_panel(
        (sys.executable, str(_CHILD), "interactive", str(exit_marker)),
        user_home=tmp_path,
        environ={},
        parse=lambda screen: marker if marker in screen else None,
        timeout_s=4,
    )
    assert result == marker
    with pytest.raises(ProcessLookupError):
        os.kill(int(exit_marker.read_text()), 0)
