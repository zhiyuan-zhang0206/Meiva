"""Value contract for resources borrowed by an in-process schedule script."""

from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from base.cluster.machine import MachineIdentityReader
from base.native_process.loaded_commit import LoadedCommit

__all__ = ["ScheduleInputs", "schedule_entry"]


# meiva:note
# Use the executing entry's machine identity, the home it resolved and its loaded-code fact.
@dataclass(frozen=True)
class ScheduleInputs:
    image: LoadedCommit
    machine: MachineIdentityReader = field(kw_only=True)
    home: Path = field(kw_only=True)


# meiva:note
# Borrow the executing schedule entry's inputs.
@contextmanager
def schedule_entry(inputs: ScheduleInputs) -> Generator[ScheduleInputs]:
    yield inputs
