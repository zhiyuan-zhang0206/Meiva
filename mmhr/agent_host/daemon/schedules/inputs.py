"""Value contract for the resources an in-process schedule script runs with."""

from dataclasses import dataclass, field
from pathlib import Path

from base.api_contracts.runtime.machine_identity import MachineIdentityReader
from base.native_process.loaded_commit import LoadedCommit

__all__ = ["ScheduleInputs"]


# meiva:note
# Use the executing entry's machine identity, the home it resolved and its loaded-code fact.
@dataclass(frozen=True)
class ScheduleInputs:
    image: LoadedCommit
    host_identity: MachineIdentityReader = field(kw_only=True)
    home: Path = field(kw_only=True)
