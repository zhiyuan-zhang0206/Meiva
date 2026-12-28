"""One guard for the whole class: no launch path may put secret material on a
command line.

`ps -eo command` shows every process's argv to any local user on macOS and Linux
alike — a wider surface than an environment, which is owner-only on both. So
every place Meiva starts a long-running process is driven here with a sentinel
secret in the environment, and the argv it builds is asserted clean. A future
launcher that reaches for `redis-cli -a`, an env-var argv splice, or an
argv-carried JSON blob fails here rather than in a `ps` listing.

The schedule launcher contract lives with the schedule-manager tests and shares
the sentinel environment and real PTY argv harness from meiva_meta_harness.pty_sessions.tests.client.secret_argv.

Agent shells receive their launch environment in the request body of the
PTY service's owner-only Unix socket. Both the service and its shells keep
secrets out of their argv.
"""

from __future__ import annotations

from pathlib import Path

from base.cluster.tests.machine_identity import machine_identity as machine_identity
from base.paths.tests.homes import short_unit_home as short_unit_home
from meiva.support.context.tests.agents import agent_uuid
from meiva_meta_harness.pty_sessions.tests.client.pty_shells import output_until, type_line
from meiva_meta_harness.pty_sessions.tests.client.secret_argv import (
    SECRET_ENV,
    SECRET_VALUES,
    assert_service_tree_clean,
)
from meiva_meta_harness.pty_sessions.tests.pty_service import PtyServiceProcess, service_socket
from meiva_meta_harness.pty_sessions.tests.pty_service import pty_service as pty_service


def _shell_env_report(home: Path, name: str) -> str:
    """What a secret-name lookup in the session's shell prints (empty: none is set)."""
    type_line(
        home,
        name,
        "printenv MEIVA_CLUSTER_SECRET DEEPSEEK_API_KEY; echo ENVCHECK_DONE",
    )
    return output_until(home, name, "ENVCHECK_DONE")


def test_agent_shell_session(pty_service: PtyServiceProcess, unit_home: Path) -> None:
    """An agent's own persistent shell. The create is a `new` request to the
    pty-sessions service carrying only declared launch facts. The recipe keeps
    the secrets out of the service's and shell's argv and the shell environment."""
    from base.paths import workspaces_root
    from meiva.shell.session_env import session_environment
    from meiva.shell.sessions import session_host
    from meiva.support.sessions.backend import PtySessionBackend, get_shell_backend
    from meiva.support.sessions.pty.client import PtyClientConfig

    name = "meiva-agent-1-shell-3-probe"
    cwd = workspaces_root(home=unit_home) / "1"
    cwd.mkdir(parents=True, exist_ok=True)
    host = session_host(SECRET_ENV)
    backend = PtySessionBackend(PtyClientConfig(socket_path=service_socket(unit_home)), unit_home)
    assert backend.new_session(
        name,
        "",
        cwd,
        env=session_environment(host, activate_venv=False, agent_id=agent_uuid(1)),
    )
    assert get_shell_backend(home=unit_home).has_session(name)

    report = _shell_env_report(unit_home, name)
    for secret in SECRET_VALUES:
        assert secret not in report, f"{secret!r} leaked into the shell's environment"
    assert_service_tree_clean(pty_service, label="meiva.shell.sessions.create_session")
