"""meiva.shell unit tests for the one-shot `run(cmd)`.

Persistent sessions are the agent host's; their end-to-end tests run with the host in
`meiva_meta_harness/deploy_tools/composition/tests/host/test_host_shells.py`.
"""

import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

import meiva
from base.host.boundary.untyped import object_of
from meiva.sdk_surface import process_context
from meiva.support.context.tests.agents import fixture_workspace
from meiva.tests.fixtures.pin_agent import pin_agent

pytestmark = [pytest.mark.usefixtures("sdk_model_owner")]


# ─── meiva.shell.run (one-shot subprocess) ───


def test_run_returns_plain_tuple_on_nonzero_exit() -> None:
    result = meiva.shell.run("echo hi; echo err >&2; exit 3")
    assert type(result) is tuple
    assert result == ("hi\n", "err\n", 3)


def test_run_timeout_stops_the_background_child() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        meiva.shell.run("sleep 30 & echo $!; wait", timeout=1.0)
    output = object_of(getattr, caught.value, "output")
    assert isinstance(output, (bytes, str))
    child_pid = int(output)
    with suppress(psutil.NoSuchProcess):
        child = psutil.Process(child_pid)
        if child.status() != psutil.STATUS_ZOMBIE:
            child.wait(timeout=2)


# meiva:note
# This process has no agent host, so there is nowhere to move the command to.
def test_run_stops_a_slow_command_it_cannot_move() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        meiva.shell.run("sleep 300 & echo $!; wait", wait=0.5)
    output = object_of(getattr, caught.value, "output")
    assert isinstance(output, (bytes, str))
    child = int(output)
    with suppress(psutil.NoSuchProcess):
        psutil.Process(child).wait(timeout=5)
    assert not psutil.pid_exists(child)


def test_run_projects_the_bound_environment(tmp_path: Path) -> None:
    bound = process_context.require_bound_context()
    process_context.bind_context(
        replace(
            bound,
            environ={
                "DEEPSEEK_API_KEY": "secret",
                "MEIVA_AGENT_ID": "01900000-0000-7000-8000-000000000081",
            },
        )
    )
    try:
        output, _, status = meiva.shell.run(
            'printf "%s:%s" "$MEIVA_AGENT_ID" "${DEEPSEEK_API_KEY-unset}"', cwd=tmp_path
        )
    finally:
        process_context.bind_context(bound)
    assert (output, status) == ("01900000-0000-7000-8000-000000000081:unset", 0)


# meiva:note
# With no cwd the command runs in the workspace registered on the bound identity (consistent with
# the `meiva.files` relative path base).
def test_run_default_cwd_is_workspace() -> None:
    pin_agent(5)
    stdout, _, _ = meiva.shell.run("pwd")
    assert Path(stdout.strip()).resolve() == fixture_workspace(5).resolve()
