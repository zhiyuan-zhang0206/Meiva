# meiva:note
# The parent's side of the exec child boundary: the launch plan it hands the child (argv,
# environment and working directory as values), and how it reads the child's outcome back.
#
# Used by the spawn path in `_subprocess.py`: it launches the plan and maps the result
# envelope onto the `ExecResult` sum type.

from __future__ import annotations

import signal
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from base.host.env.agent_env import AGENT_ID_ENV, MEIVA_WORKSPACE_ENV
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.paths import agent_workspace_path
from meiva_harness.agent.execution.parent_facts import ParentFacts as ParentFacts
from meiva_harness.agent.execution.protocol import ResultPayload

from ._result import (
    CompactSummary,
    ExecChildError,
    ExecCrashed,
    ExecLifecycleKind,
    ExecResult,
    StreamCap,
    append_block,
    construct_exec_result,
    lifecycle_kind_from_name,
)


@dataclass(frozen=True)
class ChildLaunch:
    argv: tuple[str, ...]
    env: Mapping[str, str]
    cwd: Path


def _cwd_is_inside_checkout(cwd: Path, checkout_root: Path) -> bool:
    return (
        cwd.is_relative_to(checkout_root)
        and not cwd.is_relative_to(checkout_root / ".worktrees")
        and not cwd.is_relative_to(checkout_root / ".claude" / "worktrees")
    )


# meiva:note
# The child's launch: the closed EXEC_CHILD recipe built from the Meiva Harness launch facts, plus
# the envelope launch facts (request/result paths, agent identity, process profile, host SDK
# socket). The agent's settings travel in the request file's launch block, never in the
# environment, so an unbound child cannot inherit another agent's pins.
#
# A child spawned outside its interpreter checkout drops VIRTUAL_ENV so a bare uv command
# cannot target a different checkout's editable install. Children running inside their own
# checkout preserve their venv identity.
def plan_child_launch(
    parent: ParentFacts,
    agent_id: UUID | None,
    request_path: Path,
    result_path: Path,
) -> ChildLaunch:
    facts = {
        "MEIVA_PROCESS_PROFILE": "agent",
        "MEIVA_EXEC_REQUEST_FILE": str(request_path),
        "MEIVA_EXEC_RESULT_FILE": str(result_path),
    }
    if agent_id is not None:
        facts[AGENT_ID_ENV] = str(agent_id)
        facts[MEIVA_WORKSPACE_ENV] = str(agent_workspace_path(parent.meiva_home, agent_id))
    if parent.host_sdk is not None:
        facts["MEIVA_HOST_SDK_SOCKET"] = str(parent.host_sdk.socket)
    env = process_environment(
        ProcessKind.EXEC_CHILD,
        environ=parent.environ,
        homes=ProcessHomes(parent.user_home, parent.host_home, parent.meiva_home),
        launch_facts=facts,
    )
    if parent.source_root is not None and not _cwd_is_inside_checkout(
        parent.cwd, parent.source_root
    ):
        _ = env.pop("VIRTUAL_ENV", None)
    argv = (
        parent.executable,
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_harness.agent.execution.child",
    )
    return ChildLaunch(argv=argv, env=env, cwd=parent.cwd)


# meiva:note
# The payload that stands for a result envelope that was never written, when the exit code alone
# explains it, else None: the caller then classifies from its own flags (SIGKILL, watchdog, the
# agent's own os._exit). Exit code 124 is the watchdog hard-exit (timeout(1) convention): the
# parent sent no signal because the child was unreachable, so it surfaces as a crash unless the
# parent's own timeout flag confirms the deadline outcome.
def payload_without_envelope(returncode: int | None) -> ResultPayload | None:
    if returncode == 124:
        return ResultPayload(
            kind="timed_out",
            exc_type="TimeoutError",
            exc_msg="exec child watchdog fired — the parent never signalled it",
        )
    return None


def _format_returncode(returncode: int) -> str:
    if returncode < 0:
        try:
            sig_name = signal.Signals(-returncode).name
        except ValueError:
            return f"returncode={returncode}"
        return f"returncode={returncode} [{sig_name}]"
    return f"returncode={returncode}"


def _abort_message(returncode: int | None) -> str:
    causes = "SIGKILLed, watchdog, or the agent's own os._exit"
    if returncode is None:
        return f"the exec child exited without writing a result envelope ({causes})"
    return (
        "the exec child exited without writing a result envelope "
        f"({_format_returncode(returncode)}; {causes})"
    )


# meiva:note
# The compaction, lifecycle kind or exception the child's outcome stands for, or None for a clean exit. A
# crash, or a signal exception the agent raised itself (KeyboardInterrupt / TimeoutError written
# by its own code), is an `ExecChildError`: when the parent's flags confirm the signal,
# `construct_exec_result` still lets cancel and timeout outrank it.
def _child_outcome(
    payload: ResultPayload | None,
    envelope_error: str | None,
    *,
    returncode: int | None,
) -> ExecLifecycleKind | CompactSummary | BaseException | None:
    if envelope_error is not None:
        return ExecChildError("exec_result_envelope_invalid", envelope_error, None)
    if payload is not None and payload.compact_summary is not None:
        return CompactSummary(payload.compact_summary)
    if payload is not None and payload.kind == "lifecycle" and payload.lifecycle_type:
        kind = lifecycle_kind_from_name(payload.lifecycle_type)
        if kind is None:
            return ExecChildError(
                "unknown_lifecycle_class",
                "child reported unknown lifecycle class " + repr(payload.lifecycle_type),
                None,
            )
        return kind
    if payload is not None and payload.exc_type:
        return ExecChildError(payload.exc_type, payload.exc_msg or "", payload.full_traceback)
    if payload is None:
        return ExecChildError(
            "exec_subprocess_aborted",
            _abort_message(returncode),
            None,
        )
    return None


def result_from_payload(
    output: str,
    payload: ResultPayload | None,
    *,
    cancelled: bool,
    timed_out: bool,
    envelope_error: str | None = None,
    stream_cap: StreamCap | None = None,
    returncode: int | None = None,
) -> ExecResult:
    """Map the child's outcome onto the `ExecResult` sum type.

    The parent's cancel/timeout flags stay authoritative (same construction
    priority as the old thread loop); the child's kind is advisory except for
    lifecycle — the envelope carries the `LifecycleExit` class name, which the
    parent reconstructs for the dispatcher's isinstance match. A missing
    envelope with a non-zero exit (agent called os._exit) becomes a crash with
    an explanatory error.

    The child prints a crash's traceback in the order of its output, but the
    agent's code may have closed or replaced the stream it prints to: a
    traceback that did not arrive is taken from the envelope.
    """
    outcome = _child_outcome(payload, envelope_error, returncode=returncode)
    result = construct_exec_result(
        output,
        outcome,
        cancelled=cancelled,
        timed_out=timed_out,
        stream_cap=stream_cap,
        code_reached=(payload.code_reached if payload is not None else None),
    )
    if not isinstance(result, ExecCrashed):
        return result
    agent_traceback = None if payload is None else payload.agent_traceback
    if agent_traceback is not None and agent_traceback not in output:
        output = append_block(output, agent_traceback)
    # The child formatted the full (unfiltered) traceback — the dispatcher
    # logs it instead of formatting the placeholder exception locally.
    return replace(
        result,
        output=output,
        full_traceback=None if payload is None else payload.full_traceback,
        explained=agent_traceback is not None,
    )
