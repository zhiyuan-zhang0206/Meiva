# meiva:note
# The decision half of exec result dispatch: which outcome an `ExecResult` is, whether the turn
# halts, the status and the text handed to the envelope, and which markers the envelope carries.
# `node.dispatch_exec_result` wraps and logs what this plan says.
# meiva:link meiva_harness/agent/graph/exec/docs/exec.md

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from base.agents.messages.inbound import InterruptReason
from meiva_harness.messages.kwargs import ExecStatus

from ._result import (
    ExecCancelled,
    ExecCompacted,
    ExecCrashed,
    ExecDone,
    ExecLifecycle,
    ExecResult,
    ExecTimedOut,
    append_block,
)

SYSTEM_HALT_NOTE = (
    "[system halt] You just called meiva.self.compact; your context has been compacted "
    "and you will continue as the same agent\n"
)


class DispatchKind(Enum):
    DONE = "done"
    COMPACT = "compact"
    LIFECYCLE = "lifecycle"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"
    CRASHED = "crashed"


# meiva:note
# What the shell logs about a crash: the exception, and the type and message the child reported
# (or the parent-side exception's own) that the user-facing signals carry.
@dataclass(frozen=True)
class CrashFacts:
    exc: BaseException
    exc_type: str
    exc_msg: str
    child_traceback: str | None


# meiva:note
# The outcome of one exec as values; the shell executes it (wrap, log). A compaction carries the
# summary that replaces the history, so no ToolMessage is written and the turn goes on. `halt_log` words the halt line a lifecycle outcome logs. `boot_failed` marks a child
# that died before the agent's code ran, the user-visible boot-failure signal.
@dataclass(frozen=True)
class DispatchPlan:
    kind: DispatchKind
    halted: bool
    status: ExecStatus
    body: str
    cancel_reason: InterruptReason = InterruptReason.USER
    compact_summary: str | None = None
    halt_log: str | None = None
    crash: CrashFacts | None = None
    boot_failed: bool = False

    @property
    def cancelled(self) -> bool:
        return self.kind is DispatchKind.CANCELLED

    @property
    def timed_out(self) -> bool:
        return self.kind is DispatchKind.TIMED_OUT


# meiva:note
# What the agent is told about a crash its output does not explain. Without it an empty output would
# read as "ran, produced no output" though the crash may have happened BEFORE the agent's code ran,
# and output printed before a kill would read as a finished run.
#
# `code_reached` is the child's own flag: False = boot-phase crash (the code was NOT executed),
# True = the user-code phase was entered (completion is not implied), None = unknown (older
# child / parent-side construction failure). The type and message name the failure so the agent
# can stop retrying something a retry cannot fix (e.g. a bootstrap fetch failure).
def _crash_note(crash: CrashFacts, *, code_reached: bool | None, has_output: bool) -> str:
    if code_reached is False:
        verdict = "execution failed before running your code — the code was NOT executed"
    elif has_output:
        verdict = (
            "the run did not finish; your code may have had effects beyond the output above; "
            "inspect state before retrying"
        )
    elif code_reached is True:
        verdict = "your code may have had effects, but no output was recovered; inspect state before retrying"
    else:
        verdict = (
            "no output was recovered — whether the code executed is unknown; "
            "inspect the current state before retrying"
        )
    return f"[exec crashed: {verdict}]\n{crash.exc_type}: {crash.exc_msg}".rstrip() + "\n"


def _crash_body(result: ExecCrashed, crash: CrashFacts) -> str:
    output = result.output
    if output and result.explained:
        return output
    note = _crash_note(crash, code_reached=result.code_reached, has_output=bool(output))
    return append_block(output, note)


def _crash_facts(result: ExecCrashed) -> CrashFacts:
    exc = result.exc
    return CrashFacts(
        exc=exc,
        exc_type=getattr(exc, "exc_type", None) or type(exc).__name__,
        exc_msg=getattr(exc, "exc_msg", None) or str(exc),
        child_traceback=result.full_traceback,
    )


# meiva:note
# Map the `ExecResult` sum type to its dispatch plan. Lifecycle priority (lifecycle always wins
# the cancel/timeout race) is decided at the construction site, `construct_exec_result` in
# `_result.py`; this match consumes the sum type directly. Exhaustiveness: pyright strict and
# match narrowing make a forgotten variant a static error.
#
# A compaction appends its note after the agent's own output. A timeout is ordinary feedback,
# not a stop-turn signal: the envelope hints at long-running primitives and the next LLM round
# adapts. A crash's `output` normally carries the agent-facing traceback; one that does not is
# never passed on as it is, so it says what happened.
def plan_dispatch(result: ExecResult) -> DispatchPlan:
    match result:
        case ExecCompacted(output=output, summary=summary):
            return DispatchPlan(
                DispatchKind.COMPACT,
                halted=False,
                status=ExecStatus.HALTED,
                body=append_block(output, SYSTEM_HALT_NOTE),
                compact_summary=summary,
                halt_log="system_halt (compact)",
            )
        case ExecLifecycle(output=output, kind=kind):
            return DispatchPlan(
                DispatchKind.LIFECYCLE,
                halted=True,
                status=ExecStatus.HALTED,
                body=output,
                halt_log=f"lifecycle {kind.value}",
            )
        case ExecCancelled(output=output, reason=reason):
            return DispatchPlan(
                DispatchKind.CANCELLED,
                halted=True,
                status=ExecStatus.CANCELLED,
                body=output,
                cancel_reason=reason,
            )
        case ExecTimedOut(output=output):
            return DispatchPlan(
                DispatchKind.TIMED_OUT, halted=False, status=ExecStatus.TIMED_OUT, body=output
            )
        case ExecCrashed(code_reached=code_reached):
            crash = _crash_facts(result)
            return DispatchPlan(
                DispatchKind.CRASHED,
                halted=False,
                status=ExecStatus.FAILED,
                body=_crash_body(result, crash),
                crash=crash,
                boot_failed=code_reached is False,
            )
        case ExecDone(output=output):
            return DispatchPlan(
                DispatchKind.DONE, halted=False, status=ExecStatus.COMPLETED, body=output
            )
