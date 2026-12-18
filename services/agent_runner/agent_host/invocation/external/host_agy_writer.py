from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from base.agents.inbox.host_write import AgentFrozenError, NotCurrentHostError
from base.agents.runtime_events.host_provider_writer import (
    acquire_provider_writer,
    holds_provider_writer,
    provider_writer_pending,
    release_provider_writer,
)
from base.host.boundary.untyped import object_of
from base.log import logger
from services.agent_runner.agent_host.invocation.host_local import HostLocalWrites
from services.agent_runner.agent_host.invocation.host_turn_types import HostTurnResult
from services.agent_runner.agent_host.invocation.settlement.cli_turns import record_cli_turn


# meiva:note
# The agent's Antigravity provider writer: one process at a time may write the agent's record, so
# the process reserves the writer before it opens and releases it once its close is confirmed. A
# turn Antigravity ran by itself is recorded under the writer that holds the record
# (`host_cli_turns`, like a Claude CLI's own turn).
@dataclass(frozen=True, slots=True)
class HostAgyWriter:
    writes: HostLocalWrites
    now: Callable[[], datetime]

    def reserve(self, agent: UUID, generation: int, writer: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.placement.generation != generation:
                raise NotCurrentHostError("Provider writer has a stale generation")
            if not authority.writable:
                raise AgentFrozenError("Agent is frozen for transfer")
            acquire_provider_writer(conn, writer=writer, generation=generation)

    def writable(self, agent: UUID, generation: int, writer: UUID) -> bool:
        with self.writes.local_turn_transaction(agent, write=False) as (conn, authority):
            return (
                authority.writable
                and authority.placement.generation == generation
                and holds_provider_writer(conn, writer=writer, generation=generation)
            )

    def retired(self, agent: UUID, generation: int, writer: UUID) -> None:
        with self.writes.local_turn_transaction(agent, write=True) as (conn, _authority):
            release_provider_writer(conn, writer=writer, generation=generation)

    def retire_stale_writer(self, agent: UUID) -> bool:
        """Retire a dead-process provider writer lock on startup recovery if writable."""
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if not authority.writable or not provider_writer_pending(conn):
                return False
            row = object_of(
                conn.execute(
                    "SELECT writer, generation FROM host_provider_writer WHERE singleton = 1"
                ).fetchone
            )
            match row:
                case (str() as raw_writer, int() as writer_generation):
                    writer = UUID(raw_writer)
                case _:
                    raise ValueError("Invalid Antigravity provider writer row")
            if writer_generation > authority.placement.generation:
                return False
            release_provider_writer(conn, writer=writer, generation=writer_generation)
        logger.warning(
            "Retired stale Antigravity provider writer {} for agent {} on startup recovery",
            writer,
            agent,
        )
        return True

    def record_turn(
        self, agent: UUID, generation: int, writer: UUID, result: HostTurnResult
    ) -> int | None:
        """Record a turn of Antigravity's own: the inbox id it follows, or None if known."""
        key = f"meiva.agy-cli-turn.v1:{result.session_id}:{result.provider_turn_id}"
        with self.writes.local_turn_transaction(agent, write=True) as (conn, authority):
            if authority.placement.generation != generation or not holds_provider_writer(
                conn, writer=writer, generation=generation
            ):
                raise NotCurrentHostError("A turn of Antigravity's own has no current writer")
            return record_cli_turn(conn, key, result, now=self.now())
