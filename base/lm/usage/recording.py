"""Where a process sends its finished model calls."""

import random
from collections.abc import Callable
from dataclasses import dataclass

from base.api_contracts.harness.arp.jsonl import CallUsage
from base.clock.ids import new_uuid


@dataclass(frozen=True, slots=True)
class CallRecorder:
    """Built once per process, from the process's own random source."""

    record: Callable[[CallUsage], None]
    """Takes each call as soon as it finishes. It never raises: the call's answer is paid for."""
    rng: random.Random

    def new_call_id(self) -> str:
        return new_uuid(self.rng).hex
