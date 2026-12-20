class HostRestartRequiredError(RuntimeError):
    """A hosted turn refused its bounded cancellation and owns the task slot.

    Rescheduling beside it would violate one-turn-per-agent. Letting the daemon
    exit hands recovery to its supervisor, which restarts the host. A later fresh input may start new work.
    """


class TurnStallTimeoutError(RuntimeError):
    """A hosted turn was aborted by the no-progress stall guard (host.py).

    Its ``graph.ainvoke`` made no progress for
    ``MEIVA_HOST_TURN_NO_PROGRESS_TIMEOUT_SECONDS`` and was cancelled; the turn
    task ends (the task DID unwind — that is the whole point of the bounded
    abort) and a later fresh input starts a new work. Distinct from
    ``HostRestartRequiredError``, which is raised when the cancel refuses to
    unwind: the daemon there must exit, here it must not.
    """
