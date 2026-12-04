# meiva:link schedules/README.md

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import meiva
from base.config import settings
from base.daemon.schedules.inputs import ScheduleInputs
from base.paths.home import resolve_meiva_home
from schedules.jobs.entry import cluster_timezone, open_schedule_entry
from schedules.jobs.watch.runtime_invariant_watch import run_schedule_round
from schedules.plans.schedule_identity import parse_scheduled_for

CRON = "*/5 * * * *"
_PROCESS_NAME = "runtime-invariant-watch"
_LEAD_AGENT = 405
_OPS_AGENT = 1818
_ENV_LEAD_AGENT = "MEIVA_RUNTIME_INVARIANT_LEAD_AGENT"
_ENV_OPS_AGENT = "MEIVA_RUNTIME_INVARIANT_OPS_AGENT"


def _agent_id_from_environ(environ: Mapping[str, str], env_key: str, default: int) -> int:
    raw = environ.get(env_key, "").strip()
    if not raw:
        return default
    try:
        agent_id = int(raw)
    except ValueError as exc:
        raise RuntimeError(f"{env_key} must be a numeric agent id") from exc
    if agent_id <= 0:
        raise RuntimeError(f"{env_key} must be a positive agent id")
    return agent_id


def watch_once(
    slot: datetime,
    *,
    inputs: ScheduleInputs,
    state_path: Path,
    lead_agent: int,
    ops_agent: int,
    idle_grace_seconds: int,
    confirm_rounds: int,
) -> None:
    line = run_schedule_round(
        inputs=inputs,
        state_path=state_path,
        now=datetime.now(UTC),
        process=_PROCESS_NAME,
        idle_grace_seconds=idle_grace_seconds,
        confirm_rounds=confirm_rounds,
        lead_agent=lead_agent,
        notify_agents=(lead_agent, ops_agent),
        send=meiva.agents.send_message,
    )
    zone = ZoneInfo(cluster_timezone())
    print(f"[{slot.astimezone(zone):%Y-%m-%d %H:%M %Z}] {line}", flush=True)


if __name__ == "__main__":
    home = resolve_meiva_home()
    with open_schedule_entry(
        globals().get("MEIVA_SCHEDULE_INPUTS"), home=home, process=_PROCESS_NAME
    ) as inputs:
        slot = (
            datetime.now(UTC)
            if "--once" in sys.argv
            else parse_scheduled_for(os.environ.get("MEIVA_SCHEDULED_FOR"))
        )
        watch_once(
            slot,
            inputs=inputs,
            state_path=Path("state.json"),
            lead_agent=_agent_id_from_environ(os.environ, _ENV_LEAD_AGENT, _LEAD_AGENT),
            ops_agent=_agent_id_from_environ(os.environ, _ENV_OPS_AGENT, _OPS_AGENT),
            idle_grace_seconds=settings.daemon.runtime_invariant_watch_idle_grace_seconds,
            confirm_rounds=settings.daemon.runtime_invariant_watch_confirm_rounds,
        )
