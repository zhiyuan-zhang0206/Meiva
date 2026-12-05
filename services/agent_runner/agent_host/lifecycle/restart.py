from psycopg import OperationalError

from agent.ownership.hosted import (
    LifecycleApplyAttempt,
    LifecycleKind,
    PrepareLifecycle,
    apply_hosted_lifecycle,
)
from base.agents.epochs.model import RecordExtentReader
from base.db.protocols import AsyncPool
from base.events.live.announce import publish_agent_updated
from base.events.live.bus import EventBus
from base.events.live.projection import Error
from base.log import logger
from base.native_process.runtime_incarnation import RuntimeIncarnation


async def apply_lifecycle_command(
    pool: AsyncPool,
    incarnation: RuntimeIncarnation,
    *,
    bus: EventBus,
    resume_turn: bool,
    read_extent: RecordExtentReader | None = None,
    attempt: LifecycleApplyAttempt | None = None,
    prepare: PrepareLifecycle | None = None,
) -> LifecycleKind | None:
    attempt = attempt if attempt is not None else LifecycleApplyAttempt()
    try:
        applied = await apply_hosted_lifecycle(
            pool,
            incarnation,
            resume_turn=resume_turn,
            read_extent=read_extent,
            attempt=attempt,
            prepare=prepare,
        )
    except OperationalError:
        if attempt.command_id is None:
            raise
        applied = await apply_hosted_lifecycle(
            pool,
            incarnation,
            resume_turn=resume_turn,
            read_extent=read_extent,
            attempt=attempt,
            prepare=prepare,
        )
    attempt.command_id = None
    if applied is None:
        return None
    if applied.failure is not None:
        event = Error(
            agent_id=applied.agent_id,
            content=f"Harness switch failed: {applied.failure}",
            error_class="HarnessSwitchFailed",
        )
        _ = await bus.publish_best_effort(event.model_dump_json(), context="failed harness switch")
        return None
    if applied.switch is not None:
        try:
            await publish_agent_updated(bus, applied.agent_id)
        except Exception:
            logger.opt(exception=True).warning(
                "harness switch of agent {agent_id} committed but its change hint was not "
                "published; mounted frontends refresh on their next fetch",
                agent_id=applied.agent_id,
            )
    return applied.kind
