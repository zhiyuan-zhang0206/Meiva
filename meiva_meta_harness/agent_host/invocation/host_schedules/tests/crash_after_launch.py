"""A host that dies as it starts a one-shot script: before the launch, or once the script has written.

Run as a process of its own with the engine's home, the file the script writes to and the moment.
"""

from __future__ import annotations

import os
import sys
import time
from dataclasses import replace
from pathlib import Path, PosixPath
from typing import override

from meiva_meta_harness.agent_host.invocation.host_schedules.plan import ScheduleTrigger
from meiva_meta_harness.agent_host.invocation.host_schedules.store import NewSchedule

from .engine_rig import OWNER, T0, make_rig

DIED = 73


def _exit() -> str:
    os._exit(DIED)


# An interpreter whose path is asked for only when the script is launched.
class _Fatal(PosixPath):
    @override
    def __str__(self) -> str:
        return _exit()


def main(home: Path, effects: Path, moment: str) -> None:
    def die(_pid: int, _run: object) -> None:
        while not effects.exists() or not effects.read_text():
            time.sleep(0.01)
        os._exit(DIED)

    rig = make_rig(home)
    if moment == "before":
        rig.engine.launch = replace(rig.engine.launch, interpreter=_Fatal("python"))
    else:
        rig.engine.register_process = die
    _ = rig.engine.create(
        OWNER,
        NewSchedule(
            name="once",
            description=None,
            trigger=ScheduleTrigger(kind="at", timezone="UTC", run_at=T0),
            action="script",
            timeout_seconds=60,
            next_fire_at=T0,
            created_by=f"agent:{OWNER}",
            script_text=f"with open({str(effects)!r}, 'a') as out: out.write('x')",
        ),
    )
    _ = rig.engine.tick()


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3])
