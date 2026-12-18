# meiva:note
# Daily external harness CLI update schedule.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from functools import partial

from base.host.system.hostport import process_account
from base.paths.home import resolve_meiva_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.harness.harness_cli_update import (
    PROCESS_NAME,
    default_shell_runner,
    execute_round,
)
from schedules.plans.schedule_identity import parse_scheduled_for

CRON = "30 4 * * *"


if __name__ == "__main__":
    home = resolve_meiva_home()
    # The host runs a schedule with HOME set to its own home; the harness CLIs and their logins
    # live in the account's home, which the OS account database names.
    user_home = process_account()[2]
    env = {**os.environ, "HOME": str(user_home)}
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=PROCESS_NAME
    ) as inputs:
        round_once = partial(
            execute_round,
            inputs=inputs,
            user_home=user_home,
            base_env=env,
            run_shell=default_shell_runner,
        )
        slot = (
            datetime.now(UTC)
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        )
        round_once(slot, None)
