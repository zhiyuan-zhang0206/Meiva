# meiva:note
# What an SDK load and its rollback settle on, decided from values their callers collected: the
# clock a full load keeps from the installation it replaces, and the failure a rollback ends with.
# The loader (`extensions.py`) and the installer (`install.py`) read the process and run the
# effects; these functions only choose.
# meiva:link meiva/docs/sdk-surface/install-lifetime.md

from __future__ import annotations

from collections.abc import Sequence

from base.clock import Clock
from meiva.sdk_surface.context.installation.state import Installation


# meiva:note
# The clock one load runs with: the one the caller named, else the replaced installation's
# (`previous`, absent for a first load).
def carried_clock(previous: Installation | None, clock: Clock | None) -> Clock | None:
    if clock is None and previous is not None:
        return previous.clock
    return clock


def _also_failed(exc: BaseException) -> str:
    return f"SDK rollback also failed: {type(exc).__name__}: {exc}"


# meiva:note
# The exception a rollback ends with, given the failure that triggered it (`primary`, None when
# the rollback was asked for on its own) and the failures its reversals met, in the order they ran.
# Every reversal was attempted. With a primary failure it stays primary and carries the cleanup
# failures as notes, and nothing more is raised (None: the caller re-raises the primary). With none,
# the first cleanup failure is raised and carries the later ones as notes; no failure at all is
# success.
def rollback_outcome(
    primary: BaseException | None, cleanup_failures: Sequence[BaseException]
) -> BaseException | None:
    if primary is not None:
        for exc in cleanup_failures:
            primary.add_note(_also_failed(exc))
        return None
    if not cleanup_failures:
        return None
    first, *later = cleanup_failures
    for exc in later:
        first.add_note(_also_failed(exc))
    return first
