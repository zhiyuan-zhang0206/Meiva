# meiva:note
# Daily external harness CLI update schedule.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from functools import partial

from base.host.env.agent_env import SCHEDULED_FOR_ENV
from base.paths.home import resolve_meiva_home, user_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.harness.harness_cli_update import (
    default_shell_runner,
    execute_round,
)
from schedules.plans.schedule_identity import parse_scheduled_for

CRON = "30 4 * * *"


if __name__ == "__main__":
    home = resolve_meiva_home()
    account_home = user_home()
    with open_schedule_entry(home=home) as inputs:
        round_once = partial(
            execute_round,
            inputs=inputs,
            user_home=account_home,
            base_env=os.environ,
            run_shell=default_shell_runner,
        )
        slot = (
            datetime.now(UTC)
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get(SCHEDULED_FOR_ENV))
        )
        round_once(slot, None)
