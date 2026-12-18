# meiva:note
# Runner for the external harness CLI update schedule.
# meiva:link schedules/README.md

from __future__ import annotations

import subprocess
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from base import telemetry
from base.daemon.schedules.inputs import ScheduleInputs
from base.telemetry.process_logging import init_gateway_process
from base.host.env.harness.convergence import (
    CommandResult,
    ShellRunner,
    converge_local_harness_clis,
)
from schedules.plans.harness.update_plan import decide_round

PROCESS_NAME = "harness-cli-update"
_EVENT_NAME = "harness_cli_update_round"


def default_shell_runner(command: str, *, timeout: float, env: Mapping[str, str]) -> CommandResult:
    try:
        res = subprocess.run(
            ["bash", "-c", command],
            timeout=timeout,
            capture_output=True,
            text=True,
            env=dict(env),
            check=False,
        )
        return CommandResult(
            exit_code=res.returncode,
            stdout=res.stdout or "",
            stderr=res.stderr or "",
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            exit_code=124,
            stdout=(exc.stdout or "") if isinstance(exc.stdout, str) else "",
            stderr=f"command timed out after {timeout}s",
        )


def execute_round(
    slot: datetime,
    _payload: str | None,
    *,
    inputs: ScheduleInputs,
    user_home: Path,
    base_env: Mapping[str, str],
    run_shell: ShellRunner,
) -> None:
    report = converge_local_harness_clis(
        user_home=user_home,
        meiva_home=inputs.home,
        now=slot,
        source="schedule",
        base_env=base_env,
        run_shell=run_shell,
    )
    decision = decide_round(report)
    print(f"[{slot.isoformat()}] {PROCESS_NAME}: {decision.log_line}")
    init_gateway_process(
        name=PROCESS_NAME,
        machine_reader=inputs.machine.name,
        image=inputs.image,
        home=inputs.home,
    )
    telemetry.emit("telemetry", _EVENT_NAME, attributes=dict(decision.telemetry_payload))
    if decision.failure_message:
        raise RuntimeError(decision.failure_message)
