# meiva:note
# External harness CLI update plan and job runner tests.
# meiva:link schedules/README.md

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from base.native_process.loaded_commit import LoadedCommit
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from mmhr.agent_host.daemon.schedules.builtin_schedules import load_manifest
from mmhr.agent_host.daemon.schedules.inputs import ScheduleInputs
from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from mmhr.host.env.harness.catalog import CLAUDE_REQUIRED_FLAGS
from mmhr.host.env.harness.convergence import (
    CommandResult,
    ConvergenceReport,
    HarnessUpdateOutcome,
)
from schedules.jobs.harness.harness_cli_update import execute_round
from schedules.plans.harness.update_plan import decide_round

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SLOT = datetime(2026, 11, 3, 4, 30, tzinfo=UTC)
_ALL_CLAUDE_HELP = "\n".join(f"  {flag}  desc" for flag in CLAUDE_REQUIRED_FLAGS)


def test_manifest_declares_harness_cli_update() -> None:
    manifest = load_manifest(_REPO_ROOT / "schedules" / "manifest.json")
    entry = next(item for item in manifest if item.name == "harness-cli-update")

    schedules = _REPO_ROOT / "schedules"
    script = schedules / "jobs/harness/harness-cli-update-schedule.py"
    assert entry.script == script.relative_to(schedules).as_posix()
    assert script.is_file()


def test_decide_round_success() -> None:
    report = ConvergenceReport(
        outcomes=(
            HarnessUpdateOutcome("claude", "up_to_date", "2.1.346", "2.1.346"),
            HarnessUpdateOutcome("codex", "updated", "0.160.0", "0.168.0"),
        )
    )
    decision = decide_round(report)
    assert decision.telemetry_payload["status"] == "ok"
    assert decision.telemetry_payload["updated_count"] == 1
    assert decision.telemetry_payload["failed_count"] == 0
    assert decision.failure_message is None
    assert "1 updated, 0 failed, 1 up-to-date, 0 absent" in decision.log_line


def test_decide_round_failure() -> None:
    report = ConvergenceReport(
        outcomes=(
            HarnessUpdateOutcome(
                "claude", "failed", "2.1.322", "", detail="npm install failed: EACCES"
            ),
        )
    )
    decision = decide_round(report)
    assert decision.telemetry_payload["status"] == "failed"
    assert decision.telemetry_payload["updated_count"] == 0
    assert decision.telemetry_payload["failed_count"] == 1
    assert decision.failure_message is not None
    assert "claude (npm install failed: EACCES)" in decision.failure_message


def test_execute_round_runs_and_emits_telemetry_on_production(
    machine_identity: MachineIdentityReader,
    emitted_events: EmittedEvents,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    home = tmp_path / ".meiva"
    home.mkdir()
    user_home = tmp_path / "user"
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    for name in ("claude", "codex", "agy", "npm", "curl"):
        fake = bin_dir / name
        fake.write_text("#!/bin/sh\n")
        fake.chmod(0o755)

    inputs = ScheduleInputs(
        LoadedCommit(_REPO_ROOT, None),
        host_identity=machine_identity,
        home=home,
    )

    seen_claude_update_env: dict[str, str] = {}

    def _runner(
        command: str,
        *,
        timeout: float,
        env: Mapping[str, str],
    ) -> CommandResult:
        assert "OPENAI_API_KEY" not in env
        assert "UNRELATED" not in env
        assert env["HTTPS_PROXY"] == "http://proxy.invalid:8443"
        assert env["HOME"] == str(user_home)
        if command.endswith(" update") and "claude" in command:
            seen_claude_update_env.update(env)
            return CommandResult(exit_code=0, stdout="up to date\n", stderr="")
        if "claude" in command and "--help" in command:
            return CommandResult(exit_code=0, stdout=_ALL_CLAUDE_HELP, stderr="")
        if "claude" in command and "--version" in command:
            return CommandResult(exit_code=0, stdout="2.1.346\n", stderr="")
        if "codex" in command and "--version" in command:
            return CommandResult(exit_code=0, stdout="0.168.0\n", stderr="")
        if command.endswith(" update"):
            assert "claude" in command or "codex" in command or "agy" in command
            return CommandResult(exit_code=0, stdout="up to date\n", stderr="")
        if "agy" in command and "--version" in command:
            return CommandResult(exit_code=0, stdout="1.6.1\n", stderr="")
        assert "curl " not in command
        assert "npm install" not in command
        return CommandResult(exit_code=0, stdout="", stderr="")

    execute_round(
        _SLOT,
        None,
        inputs=inputs,
        user_home=user_home,
        base_env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/wrong",
            "HTTPS_PROXY": "http://proxy.invalid:8443",
            "CLAUDE_CONFIG_DIR": str(user_home / ".claude"),
            "OPENAI_API_KEY": "credential-fixture",
            "CODEX_HOME": "/wrong",
            "UNRELATED": "discarded",
        },
        run_shell=_runner,
    )

    assert seen_claude_update_env == {
        "PATH": seen_claude_update_env["PATH"],
        "HOME": str(user_home),
        "HTTPS_PROXY": "http://proxy.invalid:8443",
    }

    out = capsys.readouterr().out
    assert "harness-cli-update: convergence complete:" in out
    update_events = emitted_events.named("harness_cli_update_round")
    assert len(update_events) == 1
    assert update_events[0].attributes["status"] == "ok"


def test_execute_round_raises_on_failure(
    machine_identity: MachineIdentityReader,
    emitted_events: EmittedEvents,
    tmp_path: Path,
) -> None:
    home = tmp_path / ".meiva"
    home.mkdir()
    user_home = tmp_path / "user"
    bin_dir = user_home / ".local" / "bin"
    bin_dir.mkdir(parents=True)
    fake_claude = bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\n")
    fake_claude.chmod(0o755)

    inputs = ScheduleInputs(
        LoadedCommit(_REPO_ROOT, None),
        host_identity=machine_identity,
        home=home,
    )

    def _failing_runner(
        command: str,
        *,
        timeout: float,
        env: Mapping[str, str],
    ) -> CommandResult:
        if "--version" in command:
            return CommandResult(exit_code=0, stdout="2.1.322\n", stderr="")
        return CommandResult(exit_code=1, stdout="", stderr="failed to update")

    with pytest.raises(RuntimeError, match="external harness CLI update failed"):
        execute_round(
            _SLOT,
            None,
            inputs=inputs,
            user_home=user_home,
            base_env={"PATH": "/usr/bin:/bin"},
            run_shell=_failing_runner,
        )

    update_events = emitted_events.named("harness_cli_update_round")
    assert len(update_events) == 1
    assert update_events[0].attributes["status"] == "failed"
