"""Shell operations: one-shot run, background run with completion notice,
and persistent sessions."""

__all_for_meiva__ = ["run", "run_background", "sessions"]

import os
import subprocess
from pathlib import Path

from base.agents.incarnation.host_sdk import ShellNotifyPolicy
from meiva.files import agent_workspace
from meiva.sdk_surface import agent_identity, attachment_transport, process_context
from meiva.sdk_surface.validation import coerce_str, coerce_typed

from . import background, background_plan, log_ring
from . import sessions as sessions
from .session_plan import MAX_SYSTEM_TTL_SECONDS as MAX_SYSTEM_TTL_SECONDS


def run(
    cmd: str,
    *,
    cwd: str | Path | None = None,
    timeout: float = 30.0,
) -> tuple[str, str, int]:
    """Run a shell command and return `(stdout, stderr, returncode)`. Non-zero exit does not raise.

    `cwd` defaults to your tracked working directory (`meiva.cwd`). Exceeding `timeout` seconds kills the command and raises `subprocess.TimeoutExpired`. Use `run_background` to let a command finish asynchronously.
    """
    cmd = coerce_str(cmd, "cmd")
    cwd = coerce_str(cwd, "cwd", allow_none=True, allow_types=(os.PathLike,))
    timeout = coerce_typed(timeout, "timeout", (int, float))
    # stdout flows straight into the agent's context, which makes this an
    # ingestion surface like `files.read` and `web.fetch` — and the widest one,
    # since any fetcher a command happens to invoke lands here. The scan returns
    # the text byte-for-byte and only records findings, so output is unaffected.
    # Same baseline as `meiva.files.resolve`: with no explicit cwd and no
    # plugin-tracked cwd layered on top, commands run in the agent's
    # workspace; pre-identity (test / dev REPL without a bootstrap) falls
    # back to $HOME — the same base files.resolve uses, never the process
    # cwd, so the two surfaces agree in every state.
    if cwd is None:
        host_client = attachment_transport.node_host_client()
        if host_client is not None:
            cwd = str(host_client.identity().workspace)
        elif process_context.in_exec_turn():
            from meiva.files import cwd as _cwd

            cwd = str(_cwd.get())
        else:
            aid = agent_identity.agent_id()
            # agent_id() is None until a bootstrap establishes it.
            cwd = str(Path.home() if aid is None else agent_workspace(aid))
    completed = subprocess.run(  # noqa: S602
        cmd,
        shell=True,
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )
    return (completed.stdout, completed.stderr, completed.returncode)


def run_background(
    cmd: str,
    *,
    name: str,
    cwd: str | Path | None = None,
    timeout: float,
    notify: str | None = None,
) -> tuple[int, str]:
    """Start a command and return `(session_id, output_path)` immediately.

    `cmd` is a single line (join steps with `;` / `&&`, or run a script file); `name` is a
    lowercase slug like `"build"`; `cwd` defaults to your tracked working directory (`meiva.cwd`).
    It runs in a fresh persistent session; output streams to `output_path`
    (`.shell_logs/<session_id>_<name>.log` in your workspace) and the capture. On exit, the
    completion message carries the log path and the last 3 output lines, then the session closes
    automatically. `timeout` is a required hard limit in seconds (max 86400 per call, no idle
    renewal) after which the session is force-killed; extend it with `sessions.renew()`.
    `notify="always"` overrides your completion-notice policy. Interactive programs: `sessions.new`.
    """
    cmd = coerce_str(cmd, "cmd")
    name = coerce_str(name, "name")
    cwd = coerce_str(cwd, "cwd", allow_none=True, allow_types=(os.PathLike,))
    timeout = coerce_typed(timeout, "timeout", (int, float))
    raw_notify = coerce_str(notify, "notify", allow_none=True)
    if not cmd.strip():
        raise ValueError("cmd cannot be empty")
    host_client = attachment_transport.node_host_client()
    if host_client is not None:
        host_policy = _host_notify_policy(raw_notify)
        start_cwd = host_client.identity().workspace if cwd is None else Path(cwd)
        return background.start_host(
            host_client,
            cmd=cmd,
            name=name,
            cwd=start_cwd,
            timeout=timeout,
            notify=host_policy,
            python_executable=sessions.host_python_executable(),
            host=sessions.session_host(attachment_transport.host_process_environ()),
        )
    policy = background_plan.notify_policy(raw_notify)
    aid = agent_identity.require_agent_id()
    workspace = agent_workspace(aid)
    start_cwd = sessions.default_cwd(aid) if cwd is None else Path(cwd)
    return background.start(
        sessions.open_sessions(aid),
        background.BackgroundRun(
            cmd=cmd,
            name=name,
            cwd=start_cwd,
            timeout=timeout,
            notify=policy,
        ),
        background.BackgroundSite(
            agent_id=aid,
            cli=background.cli_path(),
            log_dir=log_ring.output_dir(workspace),
            host=sessions.session_host(sessions.process_environ()),
        ),
    )


def _host_notify_policy(notify: str | None) -> ShellNotifyPolicy | None:
    if notify is None:
        return None
    if notify == "always":
        return "always"
    if notify == "on_failure":
        return "on_failure"
    if notify == "never":
        return "never"
    raise ValueError(f"notify must be one of ['always', 'on_failure', 'never'], got {notify!r}")
