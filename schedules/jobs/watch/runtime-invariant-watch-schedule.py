# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from base.config import settings
from base.paths.home import resolve_meiva_home
from meiva import gateway_client
from meiva.sdk_surface import agent_identity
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
        max_delivery_attempts=daemon.runtime_invariant_watch_max_delivery_attempts,
        send_timeout_seconds=daemon.runtime_invariant_watch_send_timeout_seconds,
        lead_agent=daemon.runtime_invariant_watch_lead_agent_id,
        ops_agent=daemon.runtime_invariant_watch_ops_agent_id,
    )


def _send_bounded(agent_id: int, content: str, *, timeout_seconds: float) -> None:
    gateway_client.send_message(
        agent_id,
        content=content,
        source=agent_identity.require_actor(),
        timeout_seconds=timeout_seconds,
        max_attempts=1,
    )


if __name__ == "__main__":
    home = resolve_meiva_home()
    once = "--once" in sys.argv
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=_PROCESS_NAME
    ) as inputs:
        now = datetime.now(UTC)
        slot = now if once else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        cfg = _config_from_settings()
        watch_once(
            slot,
            inputs=inputs,
            state_path=Path("state.json"),
            now=now,
            config=cfg,
            send=partial(_send_bounded, timeout_seconds=cfg.send_timeout_seconds),
            dry_run=once,
        )
