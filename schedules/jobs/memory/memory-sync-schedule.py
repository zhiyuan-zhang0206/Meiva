# meiva:note
# Shared-memory sync schedule, hourly on every host.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from pathlib import Path

from base.host.env.process_lifecycle import ProcessKind
from base.host.env.processes import ProcessHomes, process_environment
from base.paths import vault_dir
from base.paths.home import resolve_meiva_home, user_home
from base.paths.host_home import host_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.memory.memory_sync import MemorySyncError, sync_memory, vault_runner

if __name__ == "__main__":
    home = resolve_meiva_home()
    account_home = user_home()
    with open_schedule_entry(home=home) as inputs:
        environment = process_environment(
            ProcessKind.SCHEDULE_JOB,
            environ=os.environ,
            homes=ProcessHomes(account_home, host_home(os.environ, user_home=account_home), home),
        )
        vault = vault_dir(home=home)
        try:
            outcome = sync_memory(
                vault,
                machine=inputs.host_identity.name(),
                run=vault_runner(vault, environment, python_dir=Path(sys.executable).parent),
            )
        except MemorySyncError as error:
            sys.exit(f"memory-sync: {error}")
        print(f"memory-sync: {outcome}")
