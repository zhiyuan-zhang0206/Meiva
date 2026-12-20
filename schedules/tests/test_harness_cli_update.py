# meiva:note
# External harness CLI update plan and job runner tests.
# meiva:link schedules/README.md

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

import pytest

from meiva_meta_harness.cluster.machine import MachineIdentityReader
from meiva_meta_harness.agent_host.daemon.schedules.inputs import ScheduleInputs
from meiva_meta_harness.host.env.harness.catalog import CATALOG
from meiva_meta_harness.host.env.harness.convergence import (
    CommandResult,
    ConvergenceReport,
    HarnessUpdateOutcome,
)
from base.native_process.loaded_commit import LoadedCommit
from base.telemetry.tests.capture.event_capture import EmittedEvents
from base.telemetry.tests.capture.event_capture import emitted_events as emitted_events
from schedules.jobs.harness.harness_cli_update import execute_round
from schedules.plans.harness.update_plan import decide_round

_REPO_ROOT = Path(__file__).resolve().parents[2]


# meiva:note
# These rounds never open the database their schedule inputs could lend; one that does fails here.

_SLOT = datetime(2026, 11, 3, 4, 30, tzinfo=UTC)


def test_manifest_declares_harness_cli_update() -> None:
    manifest = json.loads((_REPO_ROOT / "schedules" / "manifest.json").read_text())
    entry = next(
        item for item in manifest["builtin_schedules"] if item["name"] == "harness-cli-update"
    )

    assert entry["script"] == "jobs/harness/harness-cli-update-schedule.py"
    assert (_REPO_ROOT / "schedules" / entry["script"]).is_file()


def test_decide_round_success() -> None:
    report = ConvergenceReport(
        outcomes=(
            HarnessUpdateOutcome("claude", "up_to_date", "0.2.14", "0.2.14", "0.2.14"),
            HarnessUpdateOutcome("codex", "updated", "0.1.0", "0.2.0", "0.2.0"),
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
                "claude", "failed", "0.2.0", "0.2.14", detail="npm install failed: EACCES"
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
    fake_claude = bin_dir / "claude"
    fake_claude.write_text("#!/bin/sh\n")
    fake_claude.chmod(0o755)

    inputs = ScheduleInputs(
        LoadedCommit(_REPO_ROOT, None),
        machine=machine_identity,
        home=home,
    )

    def _runner(
        command: str,
        *,
        timeout: float,
        env: Mapping[str, str],
    ) -> CommandResult:
        assert env == {
            "PATH": env["PATH"],
            "HOME": str(user_home),
            "MEIVA_NODE_HOME": str(user_home / ".meiva" / "host"),
            "MEIVA_HOME": str(home),
            "HTTPS_PROXY": "http://proxy.invalid:8443",
        }
        for spec in CATALOG.values():
            if spec.cli in command:
                return CommandResult(exit_code=0, stdout=f"{spec.pinned_version}\n", stderr="")
        return CommandResult(exit_code=0, stdout="1.0.0\n", stderr="")

    execute_round(
        _SLOT,
        None,
        inputs=inputs,
        user_home=user_home,
        base_env={
            "PATH": "/usr/bin:/bin",
            "HOME": "/wrong",
            "HTTPS_PROXY": "http://proxy.invalid:8443",
            "OPENAI_API_KEY": "credential-fixture",
            "CODEX_HOME": "/wrong",
            "UNRELATED": "discarded",
        },
        run_shell=_runner,
    )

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
        machine=machine_identity,
        home=home,
    )

    def _failing_runner(
        command: str,
        *,
        timeout: float,
        env: Mapping[str, str],
    ) -> CommandResult:
        if "--version" in command:
            return CommandResult(exit_code=0, stdout="0.0.1\n", stderr="")
        return CommandResult(exit_code=1, stdout="", stderr="failed to install")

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
