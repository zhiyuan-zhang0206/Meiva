# meiva:note
# Bounded best-effort shell-session closure using explicitly known process groups.
#
# Closing a shell session attempts HUP, TERM and KILL, then reports known shell/job
# identities still alive. It never discovers descendants, scans the host process
# table or certifies that every process originally launched from the shell session is
# gone. Residual host processes belong to operational investigation.

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

import psutil

from base.clock import Timers
from base.daemon.pty.wire.outcome import ClosedSession, Outcome, Survivor
from base.daemon.pty.wire.survivor_role import SurvivorRole
from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import StopPlan, stop_plan
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import ProcessControl
from mmhr.pty_sessions import process_groups


@dataclass(frozen=True)
class Target:
    """One shell to close: its session name and the identity recorded at birth.

    `members` are explicitly recorded job identities. They are cleanup targets,
    not a complete inventory of the session or its descendants.
    """

    name: str
    shell: OwnedProcess
    members: tuple[OwnedProcess, ...] = ()


def _known(target: Target) -> tuple[OwnedProcess, ...]:
    return tuple(dict.fromkeys((target.shell, *target.members)))


def _present(identities: Iterable[OwnedProcess]) -> list[OwnedProcess]:
    return [identity for identity in identities if identity.live()]


def _named(identities: Iterable[OwnedProcess]) -> tuple[tuple[int, str], ...]:
    names: list[tuple[int, str]] = []
    for identity in identities:
        if not identity.live():
            continue
        try:
            name = psutil.Process(identity.pid).name()
        except psutil.NoSuchProcess:
            continue
        if identity.live():
            names.append((identity.pid, name))
    return tuple(names)


def close_sessions(
    targets: Iterable[Target],
    *,
    plan: StopPlan,
    process_control: ProcessControl,
    own_pid: int,
    timers: Timers,
) -> Outcome:
    """Attempt closure of known groups within shared grace and kill budgets.

    A gone/recycled identity is skipped. Concrete signaling/identity errors
    propagate. A known survivor is diagnostic evidence, not a host-wide scan.
    """
    entries = list(targets)
    jobs = tuple(
        member for target in entries for member in target.members if member != target.shell
    )
    escalated, _ = process_groups.stop(
        (
            (plan.signal, tuple(target.shell for target in entries)),
            (stop_plan(ProcessKind.AGENT_SHELL).signal, jobs),
        ),
        plan=plan,
        process_control=process_control,
        own_pid=own_pid,
        timers=timers,
    )
    survivors: list[Survivor] = []
    closed: list[ClosedSession] = []
    for target in entries:
        left = _present(_known(target))
        survivors.extend(
            Survivor(
                target.name,
                identity,
                SurvivorRole.SHELL if identity == target.shell else SurvivorRole.JOB,
            )
            for identity in left
        )
        if target.members and not target.shell.live():
            closed.append(ClosedSession(target.name, target.shell, _named(left)))
    return Outcome(
        plan.grace_s,
        closed=tuple(closed),
        survivors=tuple(survivors),
        escalated=escalated,
    )
