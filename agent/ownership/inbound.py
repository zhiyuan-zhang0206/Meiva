# meiva:note
# Serialize queue mutation with the admitted consumer's runtime authority.

from agent.ownership.lifecycle_plan import (
    RuntimeOwnershipLostError as RuntimeOwnershipLostError,
)
from agent.ownership.lifecycle_plan import (
    owns_inbound_row,
)
from base.agents.incarnation.write_lease import lock_owner, lock_runtime_writer
from base.db.protocols import AsyncConnectionLike
from base.native_process.runtime_incarnation import RuntimeIncarnation, StaleIncarnationError


async def lock_inbound_owner(
    conn: AsyncConnectionLike, agent_id: int, *, incarnation: RuntimeIncarnation | None
) -> None:
    if incarnation is not None:
        try:
            _ = await lock_runtime_writer(conn, incarnation.require_agent(agent_id))
        except StaleIncarnationError as exc:
            raise RuntimeOwnershipLostError(
                f"agent {agent_id} no longer owns its runtime row"
            ) from exc
        return
    row = await lock_owner(conn, agent_id)
    if (
        row is not None
        and not row.requires_lease
        and owns_inbound_row((row.generation, row.owner, row.status), incarnation=None)
    ):
        return
    raise RuntimeOwnershipLostError(f"agent {agent_id} no longer owns its runtime row")
