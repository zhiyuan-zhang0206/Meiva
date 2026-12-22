"""Host authority for native sessions bound to their Meiva Agents."""

from collections.abc import Callable
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from hashlib import sha256
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.external_bridge.wire import BridgeBinding
from base.host.boundary.untyped import object_of, object_sequence

from .bridge_contracts import BridgeClaim
from .migrate import host_db_connection

_SELECT = (
    "SELECT agent_uuid, binding_id, generation, provider, native_session_id "
    "FROM bridge_bindings WHERE state='active'"
)


class BridgeIdentityError(RuntimeError):
    def __init__(self, status: Literal[401, 403, 409], code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _digest(secret: str) -> str:
    return sha256(secret.encode()).hexdigest()


def _binding(row: object) -> BridgeBinding:
    match row:
        case (
            str() as agent,
            str() as binding,
            int() as generation,
            str() as provider,
            str() as session,
        ):
            return BridgeBinding(
                agent_uuid=UUID(agent),
                binding_id=binding,
                generation=generation,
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

    def _open(self, *, write: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db, read_only=not write, darwin=self.darwin)

    def _one(self, condition: str, args: tuple[object, ...]) -> BridgeBinding | None:
        with self._open() as conn:
            row = object_of(conn.execute(f"{_SELECT} AND {condition}", args).fetchone)
        return None if row is None else _binding(row)

    def accept_token(self, token: str) -> None:
        """Admit this machine's local token."""
        with self._open(write=True) as conn:
            _ = conn.execute(
                "INSERT INTO local_mcp_tokens VALUES (?) ON CONFLICT DO NOTHING", (_digest(token),)
            )

    def admits(self, token: str) -> bool:
        with self._open() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM local_mcp_tokens WHERE token_digest=?", (_digest(token),)
                ).fetchone()
                is not None
            )

    def require_token(self, token: str) -> None:
        if not self.admits(token):
            raise BridgeIdentityError(401, "invalid_token", "Invalid local Meiva token")

    def claimed(self, claim: BridgeClaim) -> BridgeBinding | None:
        """The binding this native session already holds."""
        return self._one(
            "provider=? AND native_session_id=?", (claim.provider, claim.native_session_id)
        )

    def bind(self, conn: Connection, agent: UUID, claim: BridgeClaim) -> None:
        """Bind a native session to its new Agent inside that Agent's birth transaction."""
        _ = conn.execute(
            "INSERT INTO bridge_bindings VALUES (?, ?, ?, ?, "
            "(SELECT coalesce(max(generation),0)+1 FROM bridge_bindings WHERE agent_uuid=?), "
            "'active')",
            (
                _digest(self.mint_secret())[:32],
                str(agent),
                claim.provider,
                claim.native_session_id,
                str(agent),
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
            raise PermissionError("The caller has no claimed session; call claim_identity first")

    def authorize(self, binding: BridgeBinding) -> None:
        """Require the exact current binding; the caller holds the Host commit gate."""
        current = self.active_binding(binding.agent_uuid)
        if current is None or current.binding_id != binding.binding_id:
            raise BridgeIdentityError(403, "binding_denied", "Bridge binding is unavailable")
        if (current.generation, current.provider, current.native_session_id) != (
            binding.generation,
            binding.provider,
            binding.native_session_id,
        ):
            raise BridgeIdentityError(
                409, "generation_mismatch", "Bridge binding scope differs from the Host"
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
