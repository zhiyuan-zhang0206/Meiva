# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

import os
import sys

import meiva
from base.agents.inbox.attention.model import AttentionPolicy, QuietHours
from base.clock import Clock
from base.config import settings
from base.paths.home import resolve_meiva_home
from schedules.jobs.attention.attention_report import PROCESS_NAME, report_round
from schedules.jobs.entry import open_schedule_entry
from schedules.plans.schedule_identity import parse_scheduled_for

if __name__ == "__main__":
    home = resolve_meiva_home()
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=PROCESS_NAME
    ) as inputs:
        clock = Clock.from_settings()
        daemon = settings.daemon
        policy = AttentionPolicy(
            reminders_enabled=daemon.attention_reminders_enabled,
            quiet=QuietHours(
                start_hour=daemon.attention_quiet_start_hour,
                end_hour=daemon.attention_quiet_end_hour,
                timezone=clock.authoritative_timezone,
            ),
            max_switches_5h=daemon.attention_max_switches_5h,
            max_switches_week=daemon.attention_max_switches_week,
        )
        slot = (
            clock.now()
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        )
        database = inputs.database()
        print(
            report_round(
                now=slot,
                policy=policy,
                recipients=tuple(daemon.attention_report_agents),
                connect=database.connect,
                send=meiva.agents.send_message,
            )
        )
