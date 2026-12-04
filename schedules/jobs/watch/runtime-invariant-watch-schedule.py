# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from pathlib import Path

import meiva
from base.config import settings
from base.paths.home import resolve_meiva_home
from schedules.jobs.entry import open_schedule_entry
from schedules.jobs.watch.runtime_invariant_watch import (
    WatchConfig,
    watch_once,
)
from schedules.plans.schedule_identity import parse_scheduled_for

CRON = "*/5 * * * *"
_PROCESS_NAME = "runtime-invariant-watch"


def _config_from_settings() -> WatchConfig:
    daemon = settings.daemon
    return WatchConfig(
        idle_grace_seconds=daemon.runtime_invariant_watch_idle_grace_seconds,
        confirm_rounds=daemon.runtime_invariant_watch_confirm_rounds,
        max_alerts_per_message=daemon.runtime_invariant_watch_max_alerts_per_message,
        acked_check_window=daemon.runtime_invariant_watch_acked_check_window,
        lead_agent=daemon.runtime_invariant_watch_lead_agent_id,
        ops_agent=daemon.runtime_invariant_watch_ops_agent_id,
    )


if __name__ == "__main__":
    home = resolve_meiva_home()
    once = "--once" in sys.argv
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=_PROCESS_NAME
    ) as inputs:
        now = datetime.now(UTC)
        slot = now if once else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        watch_once(
            slot,
            inputs=inputs,
            state_path=Path("state.json"),
            now=now,
            config=_config_from_settings(),
            send=meiva.agents.send_message,
            dry_run=once,
        )
