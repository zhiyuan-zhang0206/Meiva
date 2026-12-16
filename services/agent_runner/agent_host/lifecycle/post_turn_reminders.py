# meiva:note
# The reminders a hosted turn may leave after it settles to idle: workspace hygiene first, and
# the personal Self-Dream check only when hygiene sent no reminder this turn. Each check is
# best effort: a failure is logged and never fails the turn that already completed.

from __future__ import annotations

from pathlib import Path

import psycopg
from psycopg_pool import AsyncConnectionPool

from base.db import Database
from base.events.live.bus import EventBus
from base.log import logger
from base.paths import workspace_path
from services.agent_runner.agent_host import TurnOutcome
from services.agent_runner.agent_host.lifecycle.personal_dream import (
    check_and_remind_personal_dream,
)
from services.agent_runner.agent_host.lifecycle.workspace_hygiene import (
    check_and_remind_workspace_hygiene,
)
from services.agent_runner.agent_host.lifecycle.workspace_hygiene_policy import (
    HygieneCheckOutcome,
)
from services.agent_runner.agent_host.runtime import PersonalDreamPolicy, WorkspaceHygienePolicy


async def run_post_turn_reminders(
    agent_id: int,
    outcome: TurnOutcome,
    *,
    home: Path,
    hygiene: WorkspaceHygienePolicy,
    dream: PersonalDreamPolicy,
    now_epoch: float,
    pool: AsyncConnectionPool[psycopg.AsyncConnection],
    db: Database,
    bus: EventBus,
) -> None:
    if not outcome.completed_idle or outcome.crashed or outcome.aborted or outcome.exited:
        return
    ws = workspace_path(home, agent_id)
    hygiene_outcome: HygieneCheckOutcome | None = None
    try:
        hygiene_outcome = await check_and_remind_workspace_hygiene(
            agent_id=agent_id,
            workspace_root=ws,
            policy=hygiene,
            now_epoch=now_epoch,
            pool=pool,
            db=db,
            bus=bus,
        )
    except Exception:
        logger.opt(exception=True).warning(
            "workspace hygiene check failed for agent {agent_id} — ignoring",
            event="workspace_hygiene_check_failed",
            agent_id=agent_id,
        )
    if hygiene_outcome is HygieneCheckOutcome.REMINDED:
        return
    try:
        _ = await check_and_remind_personal_dream(
            agent_id=agent_id,
            workspace_root=ws,
            shared_memory_path=home / "vault" / "memory",
            policy=dream,
            now_epoch=now_epoch,
            pool=pool,
            db=db,
            bus=bus,
        )
    except Exception:
        logger.opt(exception=True).warning(
            "personal dream check failed for agent {agent_id} — ignoring",
            event="personal_dream_check_failed",
            agent_id=agent_id,
        )
