"""Host authority for native sessions bound to their Meiva Agents."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.host.transport.external_bridge import BridgeBinding
from base.host.boundary.untyped import object_of, object_sequence
from base.lm.harness.registry import FileSessionRegistry
from base.paths import harness_sessions_dir

from .bridge_contracts import BridgeClaim
from .migrate import host_db_connection

_SELECT = (
    "SELECT agent_uuid, binding_id, provider, native_session_id "
    "FROM bridge_bindings WHERE state='active'"
)


class BridgeIdentityError(RuntimeError):
    def __init__(self, status: Literal[401, 403, 409], code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _managed(agent: UUID) -> PermissionError:
    return PermissionError(
        f"This session is already Agent {agent}, whose session the Host runs. Do not claim it; "
        'use your Meiva SDK (the meiva package of "$MEIVA_PYTHON") to send messages.'
    )


def _digest(secret: str) -> str:
    return sha256(secret.encode()).hexdigest()


def _binding(row: object) -> BridgeBinding:
    match row:
        case (
            str() as agent,
            str() as binding,
            str() as provider,
            str() as session,
        ):
            return BridgeBinding(
                agent_uuid=UUID(agent),
                binding_id=binding,
                provider=provider,
                native_session_id=session,
            )
        case _:
            raise ValueError("Invalid stored Bridge binding")


# meiva:note
# One machine token admits every local session and the Bridge: they run as the same OS user, so a
# token per Agent would add no isolation. Which Agent a session acts as is its binding, keyed by
# the native session, never by the token.
@dataclass(frozen=True, slots=True)
class BridgeIdentityStore:
    host_db: Path
    darwin: bool
    mint_secret: Callable[[], str] = field(repr=False)
    commit_gate: AbstractContextManager[object]
    # The content of this machine's token file, read on every check so a replaced token stops working.
    local_token: Callable[[], str] = field(repr=False)

    def _open(self, *, write: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db, read_only=not write, darwin=self.darwin)

    def _one(self, condition: str, args: tuple[object, ...]) -> BridgeBinding | None:
        with self._open() as conn:
            row = object_of(conn.execute(f"{_SELECT} AND {condition}", args).fetchone)
        return None if row is None else _binding(row)

    def _sessions(self) -> FileSessionRegistry:
        """The sessions of the harness Agents this Host runs."""
        return FileSessionRegistry(harness_sessions_dir(home=self.host_db.parent))

    def admits(self, token: str) -> bool:
        """Whether `token` is this machine's local token; none is while its file is unreadable."""
        try:
            expected = self.local_token()
        except (OSError, ValueError):
            return False
        return compare_digest(token.encode(), expected.encode())

    def require_token(self, token: str) -> None:
        if not self.admits(token):
            raise BridgeIdentityError(401, "invalid_token", "Invalid local Meiva token")

    def claimed(self, claim: BridgeClaim) -> BridgeBinding | None:
        """The binding this native session already holds.

        A session the Host runs has its Agent already, so no claim may name it, bound or not.
        """
        managed = self._sessions().holder(claim.provider, claim.native_session_id)
        if managed is not None:
            raise _managed(UUID(int=managed))
        return self._one(
            "provider=? AND native_session_id=?", (claim.provider, claim.native_session_id)
        )

    def bind(self, conn: Connection, agent: UUID, claim: BridgeClaim) -> None:
        """Bind a native session to its new Agent inside that Agent's birth transaction."""
        _ = conn.execute(
            "INSERT INTO bridge_bindings VALUES (?, ?, ?, ?, 'active')",
            (
                _digest(self.mint_secret())[:32],
                str(agent),
                claim.provider,
                claim.native_session_id,
            ),
        )

    def active_binding(self, agent: UUID) -> BridgeBinding | None:
        return self._one("agent_uuid=?", (str(agent),))

    def active_bindings(self) -> list[BridgeBinding]:
        with self._open() as conn:
            rows = object_sequence(conn.execute(f"{_SELECT} ORDER BY agent_uuid").fetchall())
        return [_binding(row) for row in rows]

    def require_active(self, agent: UUID) -> None:
        if self.active_binding(agent) is None:
            if self._sessions().records(agent.int):
                raise _managed(agent)
            raise PermissionError("The caller has no claimed session; call claim_identity first")

    def authorize(self, binding: BridgeBinding) -> None:
        """Require the exact current binding; the caller holds the Host commit gate."""
        current = self.active_binding(binding.agent_uuid)
        if current is None or current.binding_id != binding.binding_id:
            raise BridgeIdentityError(403, "binding_denied", "Bridge binding is unavailable")
        if (current.provider, current.native_session_id) != (
            binding.provider,
            binding.native_session_id,
        ):
            raise BridgeIdentityError(
                409, "binding_mismatch", "Bridge binding scope differs from the Host"
            )

    def revoke(self, binding_id: str) -> UUID:
        with self.commit_gate, self._open(write=True) as conn:
            row = object_of(
                conn.execute(
                    "UPDATE bridge_bindings SET state='revoked' WHERE binding_id=? RETURNING agent_uuid",
                    (binding_id,),
                ).fetchone
            )
        match row:
            case (str() as agent,):
                return UUID(agent)
            case _:
                raise BridgeIdentityError(403, "binding_denied", "Bridge binding is unavailable")
