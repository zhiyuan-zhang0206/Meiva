# meiva:note
# Claude Code login keepalive schedule, every six hours.
# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from functools import partial

from base.host.env.agent_env import SCHEDULED_FOR_ENV
from base.paths.home import resolve_meiva_home, user_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.harness.claude_auth_keepalive import (
    default_command_runner,
    execute_round,
    locate_claude,
)
from schedules.plans.schedule_identity import parse_scheduled_for

CRON = "10 0,6,12,18 * * *"


if __name__ == "__main__":
    home = resolve_meiva_home()
    account_home = user_home()
    with open_schedule_entry(home=home) as inputs:
        round_once = partial(
            execute_round,
            inputs=inputs,
            user_home=account_home,
            base_env=os.environ,
            locate=locate_claude,
            run_command=default_command_runner,
        )
        slot = (
            datetime.now(UTC)
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get(SCHEDULED_FOR_ENV))
        )
        round_once(slot, None)
