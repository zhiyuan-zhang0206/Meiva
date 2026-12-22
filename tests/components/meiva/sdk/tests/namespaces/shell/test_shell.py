"""meiva.shell unit tests for the one-shot `run(cmd)`.

Persistent sessions are the agent host's; their end-to-end tests run with the host in
`meiva_meta_harness/deploy_tools/composition/tests/host/test_host_shells.py`.
"""

import os
import subprocess
from contextlib import suppress
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

import meiva
from meiva.sdk_surface import process_context
from meiva.tests.fixtures.pin_agent import pin_agent

pytestmark = [pytest.mark.usefixtures("sdk_model_owner")]


# ─── meiva.shell.run (one-shot subprocess) ───


def test_run_returns_stdout_stderr_and_status_on_success() -> None:
    stdout, stderr, rc = meiva.shell.run("echo hi")
    assert (stdout, stderr, rc) == ("hi\n", "", 0)


def test_run_returns_plain_tuple_on_nonzero_exit() -> None:
    result = meiva.shell.run("echo hi; echo err >&2; exit 3")
    assert type(result) is tuple
    assert result == ("hi\n", "err\n", 3)


def test_run_stderr_only_path_returns_empty_stdout() -> None:
    stdout, stderr, rc = meiva.shell.run("echo err >&2")
    assert (stdout, stderr, rc) == ("", "err\n", 0)


def test_run_shell_features_work() -> None:
    """Pipes + redirection = shell=True's main selling point."""
    stdout, _, _ = meiva.shell.run("echo abc | wc -c")
    assert stdout.strip() == "4"  # "abc\n" = 4 characters


def test_run_timeout_stops_the_background_child() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        meiva.shell.run("sleep 30 & echo $!; wait", timeout=1.0)
    child_pid = int(caught.value.output)
    with suppress(psutil.NoSuchProcess):
        child = psutil.Process(child_pid)
        if child.status() != psutil.STATUS_ZOMBIE:
            child.wait(timeout=2)


def test_run_returns_a_command_that_ends_within_the_wait() -> None:
    result = meiva.shell.run("sleep 0.2; echo done; exit 4", wait=20)
    assert type(result) is tuple
    assert result == ("done\n", "", 4)


# meiva:note
# This process has no agent host, so there is nowhere to move the command to.
def test_run_stops_a_slow_command_it_cannot_move() -> None:
    with pytest.raises(subprocess.TimeoutExpired) as caught:
        meiva.shell.run("sleep 300 & echo $!; wait", wait=0.5)
    child = int(caught.value.output)
    with suppress(psutil.NoSuchProcess):
        psutil.Process(child).wait(timeout=5)
    assert not psutil.pid_exists(child)


def test_run_timeout_is_a_hard_limit_and_excludes_wait() -> None:
    with pytest.raises(ValueError, match="not both"):
        meiva.shell.run("true", timeout=1.0, wait=1.0)


@pytest.mark.parametrize("wait", [0, -1, float("inf"), float("nan")])
def test_run_rejects_a_wait_that_never_or_already_ended(wait: float) -> None:
    with pytest.raises(ValueError, match="wait must be"):
        meiva.shell.run("true", wait=wait)


def test_run_projects_the_bound_environment(tmp_path: Path) -> None:
    bound = process_context.require_bound_context()
    process_context.bind_context(
        replace(bound, environ={"DEEPSEEK_API_KEY": "secret", "MEIVA_AGENT_ID": "81"})
    )
    try:
        output, _, status = meiva.shell.run(
            'printf "%s:%s" "$MEIVA_AGENT_ID" "${DEEPSEEK_API_KEY-unset}"', cwd=tmp_path
        )
    finally:
        process_context.bind_context(bound)
    assert (output, status) == ("81:unset", 0)


def test_run_explicit_cwd_overrides_default(tmp_path: Path) -> None:
    """When cwd= is passed, command runs in the specified directory."""
    stdout, _, _ = meiva.shell.run("pwd", cwd=str(tmp_path))
    # macOS tmp goes through /private/var/... symlink, use resolve to normalize
    assert Path(stdout.strip()).resolve() == tmp_path.resolve()


# meiva:note
# With no cwd the command runs in the agent workspace (consistent with the `meiva.files` relative
# path base), under the home the bound context carries - a directory that is not the process's own
# home.
def test_run_default_cwd_is_workspace(unit_home: Path, tmp_path: Path) -> None:
    carried = tmp_path / "carried-home"
    pin_agent(5, meiva_home=carried)
    assert unit_home != carried
    stdout, _, _ = meiva.shell.run("pwd")
    expected = carried / "workspaces" / "5"
    assert Path(stdout.strip()).resolve() == expected.resolve()
    assert expected.is_dir()  # workspace_dir mkdir on demand


def test_run_default_cwd_is_home_before_identity() -> None:
    """Identity not bound (pre-bootstrap) → falls back to $HOME — consistent with meiva.files.resolve's
    pre-identity base, both surfaces share the same base in any state."""
    original_env = os.environ.pop("MEIVA_AGENT_ID", None)
    try:
        original_context = process_context.unbind_context()
        try:
            stdout, _, _ = meiva.shell.run("pwd")
        finally:
            if original_context is not None:
                process_context.bind_context(original_context)
    finally:
        if original_env is not None:
            os.environ["MEIVA_AGENT_ID"] = original_env
    assert Path(stdout.strip()).resolve() == Path.home().resolve()
