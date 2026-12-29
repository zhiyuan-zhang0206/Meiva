"""Best-effort signals for known PTY process groups, with birth checks.

No process enumeration or descendant discovery occurs here. A surviving known
identity can be reported; an empty result says nothing about untracked jobs.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from base.clock import Timers
from base.host.env.processes import StopPlan
from base.native_process.ownership import OwnedProcess
from base.native_process.process_control import ProcessControl

_REFUSED_SETTLE_S = 0.25


# meiva:note
# Signal each known group once, while its recorded member still verifies.
# The caller's own group is never signaled as a batch: only the recorded birth is signaled.
# Process disappearance is normal; other OS errors propagate.
def signal(
    identities: Iterable[OwnedProcess],
    signum: int,
    *,
    process_control: ProcessControl,
    own_pid: int,
    timers: Timers,
) -> None:
    sent: set[int] = set()
    own_group = process_control.getpgid(own_pid)
    for identity in identities:
        if not identity.live():
            continue
        if identity.pid == own_pid:
            raise RuntimeError("PTY cleanup cannot signal its own process")
        try:
            group = process_control.getpgid(identity.pid)
            if not identity.live():
                continue
            if group == own_group:
                identity.send_signal(signum)
            elif group not in sent:
                process_control.killpg(group, signum)
                sent.add(group)
        except ProcessLookupError:
            continue
        except PermissionError as exc:
            # meiva:note
            # A group signal is refused while its leader is exiting: the
            # pid read `idle` at the refusal and was gone microseconds later, so the OS answered
            # as if the group were not ours. That is the disappearance this module already
            # treats as normal — a birth that outlives the short wait is the loud one, and only
            # then is the refusal a permission problem worth raising.
            if not wait((identity,), _REFUSED_SETTLE_S, timers=timers):
                continue
            raise PermissionError(
                f"PTY signal {signum} denied for group of known PID {identity.pid}: {exc}"
            ) from exc


def wait(
    identities: Iterable[OwnedProcess], timeout_s: float, *, timers: Timers
) -> tuple[OwnedProcess, ...]:
    """Poll only known identities until they exit or the bounded wait ends."""
    known = tuple(dict.fromkeys(identities))
    deadline = timers.monotonic() + timeout_s
    while True:
        remaining = tuple(identity for identity in known if identity.live())
        left = deadline - timers.monotonic()
        if not remaining or left <= 0:
            return remaining
        timers.sleep(min(0.02, left))


def stop(
    batches: Sequence[tuple[int, Sequence[OwnedProcess]]],
    *,
    plan: StopPlan,
    process_control: ProcessControl,
    own_pid: int,
    timers: Timers,
    graceful: bool = True,
) -> tuple[bool, tuple[OwnedProcess, ...]]:
    """Apply the plan with one shared wait per leg across all known PTY groups."""
    remaining = tuple(dict.fromkeys(identity for _, batch in batches for identity in batch))
    if graceful:
        for signum, batch in batches:
            signal(batch, signum, process_control=process_control, own_pid=own_pid, timers=timers)
        remaining = wait(remaining, plan.grace_s, timers=timers)
    if not remaining:
        return False, ()
    signal(
        remaining,
        plan.kill_signal,
        process_control=process_control,
        own_pid=own_pid,
        timers=timers,
    )
    return True, wait(remaining, plan.kill_wait_s, timers=timers)
