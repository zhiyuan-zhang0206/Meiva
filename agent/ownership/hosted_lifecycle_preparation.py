from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from base.agents.epochs.model import RecordExtentReader, SwitchExtents
from base.agents.incarnation.restart_transition import RestartTransition, restart_transition_of
from base.agents.messages.lifecycle_text import fast_acknowledgement_note
from base.db.protocols import AsyncConnectionLike, AsyncPool


@dataclass(frozen=True)
class LifecycleCommand:
    id: int
    kind: str
    source: str
    content: str
    transition: RestartTransition | None
    fast_ack_note: str | None

    @classmethod
    def from_row(cls, row: tuple[object, ...]) -> "LifecycleCommand":
        match row:
            case (int() as id_, str() as kind, str() as source, str() as content, payload):
                return cls(
                    id_,
                    kind,
                    source,
                    content,
                    restart_transition_of(payload),
                    fast_acknowledgement_note(payload),
                )
            case _:
                raise TypeError("a claimed lifecycle command row has columns of unexpected types")


@dataclass(frozen=True)
class PreparedHarnessSwitch:
    extents: SwitchExtents
    commit: Callable[[AsyncConnectionLike], Awaitable[None]] | None = None
    after_commit: Callable[[], None] | None = None
    failure: str | None = None
    lock_timeout: float | None = None


type PrepareLifecycle = Callable[[int, str, str | None], Awaitable[PreparedHarnessSwitch]]


def _switch_extents(
    command: LifecycleCommand,
    agent_id: int,
    stored_harness: str,
    read_extent: RecordExtentReader | None,
) -> SwitchExtents:
    transition = command.transition
    if read_extent is None or transition is None or transition.target_harness == stored_harness:
        return SwitchExtents()
    return SwitchExtents(
        leaving=read_extent(agent_id, stored_harness),
        arriving=read_extent(agent_id, transition.target_harness),
    )


async def prepare_claimed_lifecycle(
    pool: AsyncPool,
    agent_id: int,
    read_extent: RecordExtentReader | None,
    command_id: int | None,
    prepare: PrepareLifecycle | None,
) -> tuple[LifecycleCommand, str, PreparedHarnessSwitch] | None:
    if read_extent is None and prepare is None:
        return None
    async with pool.connection() as conn:
        stored = await (
            await conn.execute("SELECT harness FROM agents_meta WHERE id=%s", (agent_id,))
        ).fetchone()
        row = await (
            await conn.execute(
                "SELECT id,kind,source,content,payload FROM inbound_messages WHERE agent_id=%s "
                "AND kind IN ('restart','terminate') AND status='claimed' "
                "AND (%s::bigint IS NULL OR id=%s) ORDER BY id LIMIT 1",
                (agent_id, command_id, command_id),
            )
        ).fetchone()
    if stored is None or not isinstance(stored[0], str) or row is None:
        return None
    command = LifecycleCommand.from_row(row)
    source = stored[0]
    target = command.transition.target_harness if command.transition is not None else None
    if prepare is not None:
        return (
            command,
            source,
            await prepare(command.id, source, target if target != source else None),
        )
    return (
        command,
        source,
        PreparedHarnessSwitch(_switch_extents(command, agent_id, source, read_extent)),
    )
