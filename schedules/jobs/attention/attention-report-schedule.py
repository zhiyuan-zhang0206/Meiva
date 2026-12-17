# meiva:link base/agents/inbox/attention/README.md

from __future__ import annotations

import os
import sys

import meiva
from base.agents.inbox.attention.model import QuietHours
from base.config.domains.daemon.settings import DaemonSettings
from base.paths.home import resolve_meiva_home
from schedules.jobs.attention.attention_report import (
    PROCESS_NAME,
    read_host_attention,
    report_round,
)
from meiva.sdk_surface import process_context
from schedules.jobs.entry import open_schedule_entry
from schedules.plans.schedule_identity import parse_scheduled_for

if __name__ == "__main__":
    home = resolve_meiva_home()
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=PROCESS_NAME
    ):
        context = process_context.current_context()
        clock = context.require_clock()
        daemon = DaemonSettings.from_environment(dict(context.require_environ()))
        quiet = QuietHours(
            start_hour=daemon.attention_quiet_start_hour,
            end_hour=daemon.attention_quiet_end_hour,
            timezone=clock.authoritative_timezone,
        )
        slot = (
            clock.now()
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        )
        print(
            report_round(
                now=slot,
                quiet=quiet,
                recipients=tuple(daemon.attention_report_agents),
                read=lambda since, until: read_host_attention(home, since=since, until=until),
                send=meiva.agents.send_message,
            )
        )
