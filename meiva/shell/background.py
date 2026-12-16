# meiva:link meiva/shell/docs/shell.md
from __future__ import annotations

import contextlib
import shlex
from collections.abc import Collection
from pathlib import Path

from base.agents.incarnation.host_sdk import HostSDKClient, ShellNotifyPolicy
from base.sessions.backend import PtySessionBackend
from base.sessions.env_forwarding import cwd_is_inside_checkout
from base.sessions.pty.client import PtyClientConfig
from meiva.shell import background_plan, log_ring, session_env, session_plan
from meiva.shell.session_env import SessionHost


# meiva:note
# Create (touch) and return the log file for one background run, pruning the directory's oldest logs beyond the ring size. Touching the file up front makes the path immediately readable, so progress can be tailed mid-run. `live` is the ids of the agent's live sessions, whose logs survive the ring cap. Logs with an undelivered completion intent also survive until acceptance, so recovery can attach the original output tail.
def allocate_output_path(
    session_id: int, name: str, *, log_dir: Path, live: Collection[int]
) -> Path:
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_ring.log_path(log_dir, session_id, name)
    path.touch()
    logs = [
        log_ring.LogFile(log.name, log.stat().st_mtime)
        for log in log_dir.glob("*.log")
        if not log.with_suffix(".undelivered").exists()
    ]
    for victim in log_ring.evictions(logs, live):
        old = log_dir / victim
        old.unlink(missing_ok=True)
        old.with_suffix(".sh").unlink(missing_ok=True)
    return path


# meiva:note
# Writes the launch file and returns the command that sources it.
def write_launch_file(line: str, path: Path) -> str:
    path.write_text(background_plan.launch_file_text(line, path))
    return background_plan.source_command(path)


def _host_background_line(
    cmd: str,
    *,
    output_path: Path,
    python_executable: str,
    checkout: Path,
    sdk_socket: Path,
    agent_uuid: str,
    session_id: int,
    completion_token: str | None,
) -> str:
    if "\n" in cmd or "\r" in cmd:
        raise ValueError(
            "cmd must be a single line — join steps with ';' or '&&', or write a "
            "script file and run that"
        )
    q_path = shlex.quote(str(output_path))
    polls = int(background_plan.LOG_FLUSH_WAIT_S / background_plan.LOG_FLUSH_POLL_S)
    line = (
        f"exec 3> >(tee {q_path}); ( {cmd} ) >&3 2>&1; _ec=$?; "
        f"printf '[exit %s]\\n' \"$_ec\" >&3; exec 3>&-; "
        f'_polls=0; while [ "$_polls" -lt {polls} ]; do '
        f'case "$(tail -c {background_plan.EXIT_TAIL_BYTES} {q_path} 2>/dev/null)" in '
        f'*"[exit $_ec]") break;; esac; '
        f"sleep {background_plan.LOG_FLUSH_POLL_S}; _polls=$((_polls + 1)); done; "
    )
    if completion_token:
        notify_code = (
            "import sys; from pathlib import Path; from uuid import UUID; "
            "from base.agents.incarnation.host_sdk import HostSDKClient; "
            "HostSDKClient(Path(sys.argv[1])).complete_background_shell("
            "int(sys.argv[2]), int(sys.argv[3]), agent=UUID(sys.argv[4]), "
            "completion_token=sys.argv[5])"
        )
        line += (
            f"PYTHONPATH={shlex.quote(str(checkout))}:${{PYTHONPATH:-}} "
            f"{shlex.quote(python_executable)} -c {shlex.quote(notify_code)} "
            f'{shlex.quote(str(sdk_socket))} {session_id} "$_ec" '
            f"{shlex.quote(agent_uuid)} {shlex.quote(completion_token)} >/dev/null 2>&1 || true; "
        )
    return line + "exit $_ec"


def _ensure_pty_started(
    backend: PtySessionBackend, pty_name: str, cwd: Path, env: dict[str, str]
) -> None:
    if not backend.new_session(pty_name, "", cwd, env=env):
        raise RuntimeError(f"failed to create session {pty_name!r}")


def start_host(
    host_client: HostSDKClient,
    *,
    cmd: str,
    name: str,
    cwd: Path,
    timeout: float,
    notify: ShellNotifyPolicy | None,
    python_executable: str,
    host: SessionHost,
) -> tuple[int, str]:
    session_plan.validate_name(name)
    timeout = session_plan.validate_ttl(timeout)
    identity = host_client.identity()
    allocated = host_client.allocate_shell(
        label=name,
        cwd=str(cwd),
        ttl_seconds=timeout,
        is_background=True,
        notify_policy=notify,
    )
    backend = PtySessionBackend(
        PtyClientConfig(socket_path=allocated.pty_socket),
        allocated.pty_socket.parent.parent,
    )
    launch_path: Path | None = None
    pty_started = False
    try:
        log_dir = (
            Path(allocated.log_path).parent
            if allocated.log_path is not None
            else log_ring.output_dir(identity.workspace)
        )
        live_ids = frozenset(row.session_id for row in host_client.list_shells().sessions)
        output_path = allocate_output_path(
            allocated.session_id, name, log_dir=log_dir, live=live_ids
        )
        env = session_env.session_environment(
            host,
            activate_venv=cwd_is_inside_checkout(cwd, host.checkout),
            agent_id=identity.alias or 0,
            overrides=None,
        )
        _ensure_pty_started(backend, allocated.pty_name, cwd, env)
        pty_started = True
        line = _host_background_line(
            cmd,
            output_path=output_path,
            python_executable=python_executable,
            checkout=host.checkout,
            sdk_socket=host_client.path,
            agent_uuid=str(identity.agent),
            session_id=allocated.session_id,
            completion_token=allocated.completion_token,
        )
        launch_path = output_path.with_suffix(".sh")
        backend.send(allocated.pty_name, write_launch_file(line, launch_path))
        backend.send_keys(allocated.pty_name, "Enter")
    except Exception:
        if launch_path is not None:
            with contextlib.suppress(OSError):
                launch_path.unlink(missing_ok=True)
        if pty_started:
            with contextlib.suppress(OSError, RuntimeError):
                _ = backend.kill_session(allocated.pty_name, graceful=False)
        with contextlib.suppress(OSError, RuntimeError):
            host_client.release_shell(allocated.session_id)
        raise
    return allocated.session_id, str(output_path)
