# meiva:note
# One round of the Claude Code login keepalive: run the smallest possible `claude -p` so the
# CLI refreshes its own login and writes the rotated credentials back. This round never calls the
# OAuth refresh endpoint and never reads or writes a credentials file: the refresh token is
# single-use, and a second refresher would race a running CLI for it.
#
# A round never raises. A missing binary or a logged-out machine is a state of the machine, and a
# command that fails once will fail again; the schedule loop retries a raising round every few
# minutes, which here would be a model call per retry. The outcome is the log line and the
# `claude_auth_keepalive_round` event, whose status is `failed` for every reason but success.
# meiva:link schedules/README.md

from __future__ import annotations

import subprocess
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

from base.daemon.schedules.inputs import ScheduleInputs
from base.host.env.harness.convergence import CommandResult
from base.host.env.harness_binaries import locate_harness_binary, with_harness_path
from base.lm.harness.claude import OAUTH_TOKEN_ENV, SECRET_ENV_NAMES
from schedules.jobs.telemetry_event import emit_system_event
from schedules.plans.harness.claude_keepalive import (
    KEEPALIVE_PROMPT,
    KEEPALIVE_TIMEOUT_S,
    STATUS_TIMEOUT_S,
    TIMEOUT_EXIT_CODE,
    KeepaliveDecision,
    decide_run,
    decide_without_run,
    keepalive_argv,
    login_status_argv,
    read_login_status,
    warn_on_expiry,
)

PROCESS_NAME = "claude-auth-keepalive"
_EVENT_NAME = "claude_auth_keepalive_round"


class CommandRunner(Protocol):
    def __call__(
        self,
        argv: Sequence[str],
        *,
        timeout: float,
        env: Mapping[str, str],
        cwd: Path,
        stdin: str | None,
    ) -> CommandResult: ...


def default_command_runner(
    argv: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str],
    cwd: Path,
    stdin: str | None,
) -> CommandResult:
    try:
        res = subprocess.run(
            list(argv),
            input=stdin,
            timeout=timeout,
            capture_output=True,
            text=True,
            env=dict(env),
            cwd=cwd,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        return CommandResult(
            exit_code=TIMEOUT_EXIT_CODE,
            stdout=exc.stdout if isinstance(exc.stdout, str) else "",
            stderr=exc.stderr if isinstance(exc.stderr, str) else f"timed out after {timeout}s",
        )
    except OSError as exc:
        return CommandResult(exit_code=127, stdout="", stderr=f"cannot execute: {exc}")
    return CommandResult(exit_code=res.returncode, stdout=res.stdout or "", stderr=res.stderr or "")


# meiva:note
# Where the claude executable is on this machine, searching the PATH the round runs with and then the
# known install directories under the user's home; `None` when it is nowhere.
def locate_claude(user_home: Path, env: Mapping[str, str]) -> str | None:
    found, _ = locate_harness_binary("claude", home=user_home, path_env=env.get("PATH"))
    return found


# meiva:link schedules/README.md
def _decide(
    *,
    now: datetime,
    user_home: Path,
    base_env: Mapping[str, str],
    is_production: bool,
    locate: Callable[[Path, Mapping[str, str]], str | None],
    run_command: CommandRunner,
) -> KeepaliveDecision:
    if not is_production:
        return decide_without_run("non_production")
    if base_env.get(OAUTH_TOKEN_ENV):
        return decide_without_run("oauth_token_configured")
    env = {
        name: value
        for name, value in with_harness_path(base_env, home=user_home).items()
        if name not in SECRET_ENV_NAMES
    }
    claude = locate(user_home, env)
    if claude is None:
        return decide_without_run("claude_not_found")
    status = run_command(
        login_status_argv(claude), timeout=STATUS_TIMEOUT_S, env=env, cwd=user_home, stdin=None
    )
    login = read_login_status(status.stdout)
    if login.logged_in is False:
        return decide_without_run("not_logged_in")
    expires_at = login.expires_at
    if expires_at is not None and expires_at <= now:
        return warn_on_expiry(decide_without_run("login_expired"), expires_at, now=now)
    result = run_command(
        keepalive_argv(claude),
        timeout=KEEPALIVE_TIMEOUT_S,
        env=env,
        cwd=user_home,
        stdin=KEEPALIVE_PROMPT,
    )
    return warn_on_expiry(
        decide_run(result.exit_code, result.stdout, result.stderr), expires_at, now=now
    )


def execute_round(
    slot: datetime,
    _payload: str | None,
    *,
    inputs: ScheduleInputs,
    user_home: Path,
    base_env: Mapping[str, str],
    is_production: bool,
    locate: Callable[[Path, Mapping[str, str]], str | None],
    run_command: CommandRunner,
) -> None:
    decision = _decide(
        now=slot,
        user_home=user_home,
        base_env=base_env,
        is_production=is_production,
        locate=locate,
        run_command=run_command,
    )
    print(f"[{slot.isoformat()}] {PROCESS_NAME}: {decision.log_line}")
    attributes = dict(decision.telemetry_payload)
    if is_production:
        attributes.setdefault("login_expiry_timestamp_seconds", 0.0)
        attributes["slot_timestamp_seconds"] = slot.timestamp()
    emit_system_event(
        _EVENT_NAME,
        attributes,
        process=PROCESS_NAME,
        producer=inputs.producer,
        machine_reader=inputs.machine.name,
        image=inputs.image,
        home=inputs.home,
    )
