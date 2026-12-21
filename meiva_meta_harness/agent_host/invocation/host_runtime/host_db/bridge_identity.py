"""Host authority for pre-provisioned Local model and Bridge daemon identities."""

from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from sqlite3 import Connection
from typing import Literal
from uuid import UUID

from base.api_contracts.agent_contract import Harness
from base.api_contracts.external_bridge.wire import BridgeBinding
from base.api_contracts.host.self_capability import canonical_agent_uuid
from base.host.boundary.untyped import object_of

from .bridge_contracts import (
    BridgeClaim,
    BridgeClaimResult,
    BridgeClientCredentials,
    BridgeGrant,
    IssueBridgeGrant,
    ProvisionBridgeClient,
)
from .migrate import host_db_connection

_GRANT_TTL_SECONDS = 300


class BridgeIdentityError(RuntimeError):
    def __init__(self, status: Literal[400, 401, 403, 409], code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


def _token_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


def _agent(value: str) -> UUID:
    try:
        agent = canonical_agent_uuid(value)
    except ValueError as exc:
        raise BridgeIdentityError(400, "invalid_agent", "Expected a canonical Agent UUID") from exc
    if agent != value:
        raise BridgeIdentityError(400, "invalid_agent", "Expected a canonical Agent UUID")
    return UUID(agent)


def _claim_result(row: object) -> BridgeClaimResult:
    match row:
        case (
            str() as agent,
            str() as binding,
            int() as generation,
            str() as provider,
            str() as session,
            str() as state,
        ):
            return BridgeClaimResult.model_validate(
                {
                    "agent_uuid": UUID(agent),
                    "binding_id": binding,
                    "generation": generation,
                    "provider": provider,
                    "native_session_id": session,
                    "state": state,
                }
            )
        case _:
            raise ValueError("Invalid stored Bridge binding")


@dataclass(frozen=True, slots=True)
class BridgeIdentityStore:
    host_db: Path
    darwin: bool
    clock: Callable[[], datetime]
    mint_secret: Callable[[], str]
    commit_gate: AbstractContextManager[object]
    provisioned: Mapping[UUID, Harness]

    def _open(self, *, write: bool = False) -> AbstractContextManager[Connection]:
        return host_db_connection(self.host_db, read_only=not write, darwin=self.darwin)

    def require_provisioned(self, agent_uuid: str) -> UUID:
        agent = _agent(agent_uuid)
        if agent not in self.provisioned:
            raise BridgeIdentityError(
                403, "agent_unavailable", "Agent has no pre-provisioned Bridge home"
            )
        return agent

    def provision(self, request: ProvisionBridgeClient) -> BridgeClientCredentials:
        agent = self.require_provisioned(request.agent_uuid)
        client_id = self.mint_secret()
        model_token, daemon_token = self.mint_secret(), self.mint_secret()
        with self.commit_gate, self._open(write=True) as conn:
            _ = conn.execute(
                "INSERT INTO bridge_clients VALUES (?, ?, ?, ?)",
                (
                    client_id,
                    str(agent),
                    _token_digest(model_token),
                    _token_digest(daemon_token),
                ),
            )
        return BridgeClientCredentials(
            client_id=client_id,
            agent_uuid=str(agent),
            model_token=model_token,
            daemon_token=daemon_token,
        )

    def local_principal(self, token: str) -> tuple[str, str] | None:
        with self._open() as conn:
            row = object_of(
                conn.execute(
                    "SELECT client_id, agent_uuid FROM bridge_clients WHERE model_token_digest=?",
                    (_token_digest(token),),
                ).fetchone
            )
        match row:
            case (str() as client, str() as agent) if UUID(agent) in self.provisioned:
                return client, agent
            case _:
                return None

    def daemon_principal(self, token: str) -> str:
        with self._open() as conn:
            row = object_of(
                conn.execute(
                    "SELECT client_id FROM bridge_clients WHERE daemon_token_digest=?",
                    (_token_digest(token),),
                ).fetchone
            )
        match row:
            case (str() as client,):
                return client
            case _:
                raise BridgeIdentityError(
                    401, "invalid_daemon_token", "Invalid Bridge daemon credential"
                )

    def issue(self, request: IssueBridgeGrant) -> BridgeGrant:
        grant, pairing = self.mint_secret(), self.mint_secret()
        with self.commit_gate, self._open(write=True) as conn:
            agent = self._require_client(conn, request.client_id, request.provider)
            self._require_unbound(conn, agent, request.provider, request.native_session_id)
            expires_at = self.clock().timestamp() + _GRANT_TTL_SECONDS
            _ = conn.execute(
                "DELETE FROM bridge_claim_grants WHERE agent_uuid=? AND NOT EXISTS "
                "(SELECT 1 FROM bridge_bindings WHERE claim_digest=grant_digest)",
                (agent,),
            )
            _ = conn.execute(
                "INSERT INTO bridge_claim_grants VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    _token_digest(grant),
                    request.client_id,
                    agent,
                    request.provider.value,
                    request.native_session_id,
                    sha256(pairing.encode()).digest(),
                    expires_at,
                ),
            )
        return BridgeGrant(claim_grant=grant, pairing=pairing, expires_at=expires_at)

    def _require_client(self, conn: Connection, client: str, provider: Harness) -> str:
        row = object_of(
            conn.execute(
                "SELECT agent_uuid FROM bridge_clients WHERE client_id=?",
                (client,),
            ).fetchone
        )
        match row:
            case (str() as agent,) if self.provisioned.get(UUID(agent)) == provider:
                return agent
            case _:
                raise BridgeIdentityError(
                    403, "agent_unavailable", "Client has no Bridge home for this provider"
                )

    @staticmethod
    def _require_unbound(conn: Connection, agent: str, provider: Harness, session: str) -> None:
        if (
            conn.execute(
                "SELECT 1 FROM bridge_bindings WHERE state <> 'revoked' "
                "AND (agent_uuid=? OR (provider=? AND native_session_id=?))",
                (agent, provider.value, session),
            ).fetchone()
            is not None
        ):
            raise BridgeIdentityError(
                409, "binding_exists", "Revoke the current binding before claiming"
            )

    def claim(self, client: str, request: BridgeClaim) -> BridgeClaimResult:
        result, _ = self.claim_with_status(client, request)
        return result

    def claim_with_status(
        self, client: str, request: BridgeClaim
    ) -> tuple[BridgeClaimResult, bool]:
        agent = str(_agent(request.agent_uuid))
        digest = _token_digest(request.claim_grant)
        with self.commit_gate, self._open(write=True) as conn:
            if self._require_client(conn, client, request.provider) != agent:
                raise BridgeIdentityError(
                    403, "agent_unavailable", "Client is scoped to another Agent"
                )
            result = self._replay(conn, client, request, digest)
            if result is not None:
                return result, False
            self._require_unbound(conn, agent, request.provider, request.native_session_id)
            verifier = self._grant_verifier(conn, client, request, digest)
            return self._insert_binding(conn, client, request, digest, verifier), True

    @staticmethod
    def _replay(
        conn: Connection,
        client: str,
        request: BridgeClaim,
        digest: str,
    ) -> BridgeClaimResult | None:
        row = object_of(
            conn.execute(
                "SELECT agent_uuid, binding_id, generation, provider, native_session_id, state, claim_digest "
                "FROM bridge_bindings WHERE client_id=? AND operation_key=?",
                (client, request.operation_key),
            ).fetchone
        )
        if row is None:
            return None
        match row:
            case (
                str() as agent,
                str() as binding_id,
                int() as generation,
                str() as provider,
                str() as session,
                str() as state,
                str() as stored,
            ) if (agent, provider, session, stored) == (
                request.agent_uuid,
                request.provider.value,
                request.native_session_id,
                digest,
            ):
                return _claim_result((agent, binding_id, generation, provider, session, state))
            case _:
                raise BridgeIdentityError(
                    409, "claim_conflict", "Operation key is already used by a different claim"
                )

    def _grant_verifier(
        self,
        conn: Connection,
        client: str,
        request: BridgeClaim,
        digest: str,
    ) -> bytes:
        row = object_of(
            conn.execute(
                "SELECT pairing_verifier FROM bridge_claim_grants WHERE grant_digest=? "
                "AND client_id=? AND agent_uuid=? AND provider=? AND native_session_id=? AND expires_at>? "
                "AND NOT EXISTS (SELECT 1 FROM bridge_bindings WHERE claim_digest=?)",
                (
                    digest,
                    client,
                    request.agent_uuid,
                    request.provider.value,
                    request.native_session_id,
                    self.clock().timestamp(),
                    digest,
                ),
            ).fetchone
        )
        match row:
            case (bytes() as verifier,):
                return verifier
            case _:
                raise BridgeIdentityError(
                    403, "grant_unavailable", "Claim grant is invalid, expired or consumed"
                )

    def _insert_binding(
        self,
        conn: Connection,
        client: str,
        request: BridgeClaim,
        digest: str,
        verifier: bytes,
    ) -> BridgeClaimResult:
        binding = _token_digest(self.mint_secret())[:32]
        row = object_of(
            conn.execute(
                "INSERT INTO bridge_bindings "
                "VALUES (?, ?, ?, ?, ?, "
                "(SELECT coalesce(max(generation),0)+1 FROM bridge_bindings WHERE agent_uuid=?), "
                "?, ?, ?, 'pending_bridge') "
                "RETURNING agent_uuid, binding_id, generation, provider, native_session_id, state",
                (
                    binding,
                    client,
                    request.agent_uuid,
                    request.provider.value,
                    request.native_session_id,
                    request.agent_uuid,
                    verifier,
                    digest,
                    request.operation_key,
                ),
            ).fetchone
        )
        return _claim_result(row)

    def require_active(self, client: str, agent: UUID) -> None:
        with self._open() as conn:
            if (
                conn.execute(
                    "SELECT 1 FROM bridge_bindings WHERE client_id=? AND agent_uuid=? AND state='active'",
                    (client, str(agent)),
                ).fetchone()
                is None
            ):
                raise PermissionError("The Local agent requires an active Bridge binding")

    def active_binding(self, agent: UUID) -> BridgeBinding | None:
        if agent not in self.provisioned:
            return None
        with self._open() as conn:
            row = object_of(
                conn.execute(
                    "SELECT agent_uuid, binding_id, generation, provider, native_session_id, state "
                    "FROM bridge_bindings WHERE agent_uuid=? AND state='active'",
                    (str(agent),),
                ).fetchone
            )
        return None if row is None else _claim_result(row)

    def authorize(self, binding: BridgeBinding, client: str, pairing: str) -> None:
        """Check the exact scope and confirm the selected native session under the Host commit gate."""
        with self._open() as conn:
            row = object_of(
                conn.execute(
                    "SELECT pairing_verifier, provider, native_session_id, generation, state "
                    "FROM bridge_bindings WHERE binding_id=? AND client_id=? AND agent_uuid=?",
                    (binding.binding_id, client, str(binding.agent_uuid)),
                ).fetchone
            )
        if self._require_pairing(row, binding, pairing) == "pending_bridge":
            with self._open(write=True) as conn:
                _ = conn.execute(
                    "UPDATE bridge_bindings SET state='active' WHERE binding_id=? AND state='pending_bridge'",
                    (binding.binding_id,),
                )

    def _require_pairing(
        self, row: object, binding: BridgeBinding, pairing: str
    ) -> Literal["active", "pending_bridge"]:
        match row:
            case (
                bytes() as verifier,
                str() as provider,
                str() as session,
                int() as generation,
                str() as state,
            ) if (
                provider,
                session,
            ) == (binding.provider, binding.native_session_id) and compare_digest(
                verifier, sha256(pairing.encode()).digest()
            ):
                if state == "revoked" or generation != binding.generation:
                    raise BridgeIdentityError(
                        409, "generation_mismatch", "Bridge binding generation is unavailable"
                    )
                if (
                    state in ("active", "pending_bridge")
                    and self.provisioned.get(binding.agent_uuid) == binding.provider
                ):
                    return "active" if state == "active" else "pending_bridge"
            case _:
                pass
        raise BridgeIdentityError(
            403, "binding_denied", "Bridge pairing or binding scope is unavailable"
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
