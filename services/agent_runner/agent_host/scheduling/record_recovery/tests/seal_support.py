from collections.abc import Awaitable, Callable

from psycopg import AsyncConnection

from base.native_process.runtime_incarnation import RuntimeIncarnation
from services.agent_runner.agent_host.scheduling.record_recovery.model import (
    PreparedSource,
    PreparedTimeline,
    TimelinePrepare,
    TimelineSeal,
)

type ProduceTimeline = Callable[
    [AsyncConnection, RuntimeIncarnation, PreparedSource], Awaitable[TimelineSeal]
]


def prepare_without_read(produce: ProduceTimeline) -> TimelinePrepare:
    async def prepare(
        _conn: AsyncConnection, owner: RuntimeIncarnation, _source: PreparedSource
    ) -> PreparedTimeline:
        async def write(conn: AsyncConnection, source: PreparedSource) -> TimelineSeal:
            return await produce(conn, owner, source)

        return PreparedTimeline(write)

    return prepare
