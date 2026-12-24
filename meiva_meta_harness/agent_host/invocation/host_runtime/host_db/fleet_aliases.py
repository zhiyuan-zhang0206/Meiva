# meiva:link meiva_meta_harness/domain/peer_contract/docs/peer-contract.md
"""This host's copy of the fleet aliases in `host.db`."""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from pathlib import Path
from sqlite3 import Connection
from uuid import UUID

from pydantic import TypeAdapter

from base.host.boundary.untyped import object_of
from meiva_meta_harness.domain.peer_contract.fleet_aliases import conflicts
from meiva_meta_harness.storage.schemas.host import HOST_DB

# A reservation this old may be overwritten. It is far longer than the time in which every host
# must answer a claim, which is what keeps two claims from both settling.
CLAIM_TTL_S = 60.0

_log = logging.getLogger(__name__)
_ROWS = TypeAdapter(list[tuple[str, int, str | None]])


class FleetAliasError(RuntimeError):
    """No alias could be claimed now; the message says why."""


def _rows(conn: Connection) -> list[tuple[str, int, str | None]]:
    found = conn.execute("SELECT agent_uuid, alias, claim FROM fleet_aliases").fetchall
    return _ROWS.validate_python(object_of(found), strict=True)


def _settled(conn: Connection) -> dict[UUID, int]:
    return {UUID(agent): alias for agent, alias, claim in _rows(conn) if claim is None}


def record_in(conn: Connection, facts: Mapping[UUID, int]) -> dict[UUID, int]:
    """Keep aliases settled elsewhere, in the caller's transaction; all that are then settled."""
    held = _settled(conn)
    for agent, alias in facts.items():
        if held.get(agent) == alias:
            continue
        if conflicts(held, agent, alias):
            # Claims cannot produce this: someone edited a table by hand.
            _log.warning("Alias %s of Agent %s conflicts with this host's", alias, agent)
            continue
        _ = conn.execute(
            "DELETE FROM fleet_aliases WHERE agent_uuid = ? OR alias = ?", (str(agent), alias)
        )
        _ = conn.execute(
            "INSERT INTO fleet_aliases (agent_uuid, alias) VALUES (?, ?)", (str(agent), alias)
        )
        held[agent] = alias
    return held


# meiva:note
# Only the Host process writes this table, through this object and `record_in`, so the cached settled aliases
# answer every lookup without opening the database (`reload` after the latter). A row with a `claim` is a reservation and
# names nobody; a row without one is settled and is never changed or removed.
class FleetAliasStore:
    def __init__(
        self,
        database: Path,
        node: str,
        *,
        darwin: bool,
        timeout_s: float,
        clock: Callable[[], float],
    ) -> None:
        self.node = node
        self._database, self._darwin, self._timeout_s = database, darwin, timeout_s
        self._clock = clock
        self._lock = threading.Lock()
        with HOST_DB.read(database, timeout_s=timeout_s) as conn:
            self._cache(_settled(conn))

    def _cache(self, aliases: dict[UUID, int]) -> None:
        self._by_agent = aliases
        self._by_alias = {alias: agent for agent, alias in aliases.items()}

    def alias(self, agent: UUID) -> int | None:
        return self._by_agent.get(agent)

    def agent(self, alias: int) -> UUID | None:
        return self._by_alias.get(alias)

    def snapshot(self) -> tuple[dict[UUID, int], dict[UUID, int]]:
        """The settled aliases and the reservations that are still in force."""
        with self._write() as conn:
            self._expire(conn)
            rows = _rows(conn)
        settled = {UUID(agent): alias for agent, alias, claim in rows if claim is None}
        reserved = {UUID(agent): alias for agent, alias, claim in rows if claim is not None}
        return settled, reserved

    def reserve(self, agent: UUID, alias: int, claim: str) -> bool:
        """Hold `alias` for `agent` under `claim`; False when this host holds it otherwise."""
        with self._lock, self._write() as conn:
            self._expire(conn)
            held = {UUID(row[0]): row[1] for row in _rows(conn)}
            if conflicts(held, agent, alias):
                return False
            _ = conn.execute(
                "INSERT INTO fleet_aliases (agent_uuid, alias, claim, claimed_at) "
                "VALUES (?, ?, ?, ?) ON CONFLICT(agent_uuid) DO UPDATE SET "
                "claim = excluded.claim, claimed_at = excluded.claimed_at "
                "WHERE fleet_aliases.claim IS NOT NULL",
                (str(agent), alias, claim, self._clock()),
            )
        return True

    def release(self, claim: str) -> None:
        with self._lock, self._write() as conn:
            _ = conn.execute("DELETE FROM fleet_aliases WHERE claim = ?", (claim,))

    def settle(self, claim: str) -> bool:
        """Settle this host's own reservation; False when another claim has taken its place."""
        with self._lock:
            with self._write() as conn:
                settled = conn.execute(
                    "UPDATE fleet_aliases SET claim = NULL, claimed_at = NULL WHERE claim = ?",
                    (claim,),
                ).rowcount
                aliases = _settled(conn)
            self._cache(aliases)
        return settled == 1

    def record(self, facts: Mapping[UUID, int]) -> None:
        """Keep aliases settled elsewhere."""
        with self._lock:
            with self._write() as conn:
                held = record_in(conn, facts)
            self._cache(held)

    def reload(self) -> None:
        """Read again what a transaction outside this object has recorded with `record_in`."""
        with self._lock, HOST_DB.read(self._database, timeout_s=self._timeout_s) as conn:
            self._cache(_settled(conn))

    def _write(self) -> AbstractContextManager[Connection]:
        return HOST_DB.write(self._database, darwin=self._darwin, timeout_s=self._timeout_s)

    def _expire(self, conn: Connection) -> None:
        _ = conn.execute(
            "DELETE FROM fleet_aliases WHERE claim IS NOT NULL AND claimed_at <= ?",
            (self._clock() - CLAIM_TTL_S,),
        )
