from sqlite3 import Connection
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.incarnation.identity import parse_agent_uuid
from base.api_contracts.runtime_event import MAX_SEQ
from base.cluster.authority.peer_contract.trust import canonical_json
from base.host.boundary.untyped import object_of

from .config import HexKey

type Position = Annotated[int, Field(ge=0, le=MAX_SEQ)]


class _FrozenModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class ForwardCompanions(_FrozenModel):
    input_ledger: HexKey | None
    unproven_inputs: HexKey | None
    timing: HexKey | None


class ForwardResumeProof(_FrozenModel):
    domain: Literal["meiva.provider-forward-resume.v1"]
    cluster: Annotated[str, Field(min_length=1, max_length=128)]
    agent: UUID
    origin_digest: HexKey
    original_owner: Annotated[str, Field(min_length=1, max_length=128)]
    source_snapshot_sha256: HexKey
    source_stage_scope_sha256: HexKey
    source_writer_fenced: Literal[True]
    unresolved_work: Annotated[int, Field(ge=0, le=0)]
    drain_receipt_sha256: HexKey
    legacy_agent_id: Annotated[int, Field(gt=0, le=MAX_SEQ)]
    legacy_epoch: Position
    legacy_placement_revision: Position
    provider_generation: Position
    harness: Literal["claude_code", "codex", "antigravity"]
    session_id: UUID
    source_registry_sha256: HexKey
    workspace_path_sha256: HexKey
    operation: UUID
    record_sha256: HexKey
    forward_floor: Annotated[int, Field(gt=0, le=MAX_SEQ)]
    prefix_anchor: HexKey
    companions: ForwardCompanions | None
    historical_status: Literal["archived_unproven"]

    @model_validator(mode="after")
    def check_identity(self) -> Self:
        _ = parse_agent_uuid(self.agent)
        if (self.harness == "antigravity") != (self.companions is not None):
            raise ValueError("forward provider companion proof does not match its harness")
        return self

    def signing_bytes(self) -> bytes:
        return canonical_json(self.model_dump(mode="json"))


# meiva:link services/agent_runner/agent_host/lifecycle/docs/owner-local.md
def stage_forward_resume(conn: Connection, payload: bytes, signature: bytes) -> None:
    _ = _decode(payload, signature)
    _require_transaction(conn)
    _ = conn.execute("""
        CREATE TABLE IF NOT EXISTS owner_forward_resume (
            singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
            payload BLOB NOT NULL,
            signature BLOB NOT NULL CHECK (length(signature) = 64)
        ) STRICT
    """)
    existing = conn.execute(
        "SELECT payload, signature FROM owner_forward_resume WHERE singleton=1"
    ).fetchall()
    if existing == [(payload, signature)]:
        return
    if existing:
        raise ValueError("an incompatible forward resume proof is already staged")
    _ = conn.execute(
        "INSERT INTO owner_forward_resume (singleton, payload, signature) VALUES (1, ?, ?)",
        (payload, signature),
    )


def read_forward_resume(conn: Connection) -> tuple[ForwardResumeProof, bytes] | None:
    _require_transaction(conn)
    if (
        conn.execute(
            "SELECT 1 FROM sqlite_schema WHERE type = 'table' AND name = 'owner_forward_resume'"
        ).fetchone()
        is None
    ):
        return None
    match object_of(
        conn.execute(
            "SELECT payload, signature FROM owner_forward_resume WHERE singleton=1"
        ).fetchall
    ):
        case [(bytes() as payload, bytes() as signature)]:
            return _decode(payload, signature), signature
        case _:
            raise ValueError("forward resume marker is missing or malformed")


def _decode(payload: bytes, signature: bytes) -> ForwardResumeProof:
    if len(payload) > 8192 or len(signature) != 64:
        raise ValueError("forward resume proof has an invalid payload or signature size")
    proof = ForwardResumeProof.model_validate_json(payload)
    if proof.signing_bytes() != payload:
        raise ValueError("forward resume proof is not canonical")
    return proof


def _require_transaction(conn: Connection) -> None:
    if not conn.in_transaction:
        raise ValueError("forward resume proof requires an Agent database transaction")
