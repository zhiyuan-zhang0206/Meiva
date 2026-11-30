from __future__ import annotations

import argparse
import asyncio
import os
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Self
from uuid import UUID

import psycopg
from pydantic import BaseModel, ConfigDict, Field, model_validator

from base.agents.history.runtime_locators import Digest, anchor_digest
from base.agents.history.transcript_timeline.record.harness import record_file
from base.agents.runtime_events.model import MAX_SEAL_EVENTS, IndexedEvent, key_bytes
from base.agents.runtime_events.store import append_events
from base.api_contracts.runtime_event import AgentId, Epoch, RuntimeEventKind
from base.db.rows import aquery_one
from base.deploy.schema.forward_markers import RUNTIME_TIMELINE_INDEX

_MAX_PROOF_BYTES = 256 * 1024


class ParentLocator(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    event: IndexedEvent
    legacy_alias_digest: Digest


class ParentProof(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    agent_id: AgentId
    epoch: Epoch
    context_id: UUID
    source_cut: UUID
    inventory_digest: Digest
    rows: tuple[ParentLocator, ...] = Field(min_length=1, max_length=MAX_SEAL_EVENTS)
    legacy_order: tuple[Digest, ...] = Field(max_length=MAX_SEAL_EVENTS)

    @model_validator(mode="after")
    def check_scope(self) -> Self:
        if any(not _valid_parent(row.event, self.epoch, self.context_id) for row in self.rows):
            raise ValueError("Staging requires a proved parent record in one epoch and context")
        positions = [(row.event.start_pos, row.event.block_pos) for row in self.rows]
        indexed = [
            (start, block) for start, block in positions if start is not None and block is not None
        ]
        if indexed != sorted(set(indexed)):
            raise ValueError("Parent locators must follow the sealed record order")
        if len({row.event.source_key for row in self.rows}) != len(self.rows):
            raise ValueError("Duplicate source identity in the proof")
        if len({row.legacy_alias_digest for row in self.rows}) != len(self.rows):
            raise ValueError("Ambiguous legacy alias in the proof")
        return self


def _valid_parent(event: IndexedEvent, epoch: int, context: UUID) -> bool:
    return (
        event.epoch == epoch
        and event.context_id == context
        and event.binding_id is not None
        and event.kind is not RuntimeEventKind.HISTORY_GAP
        and event.start_pos is not None
        and event.end_pos is not None
        and event.block_pos is not None
        and event.anchor_digest is not None
    )


@dataclass(frozen=True)
class _StagedStream:
    last_seq: int


@dataclass(frozen=True)
class _SavedProof:
    inventory_digest: bytes
    source_cut: UUID
    mapping_digest: bytes
    first_seq: int


@dataclass(frozen=True)
class _SealedRecord:
    harness: str
    locator: str
    epoch_start: int
    complete_position: int
    start_anchor_digest: str
    anchor_digest: str


def _check_parent_anchors(proof: ParentProof, record: _SealedRecord) -> None:
    file = record_file(record.harness, Path(record.locator))
    signature = file.watch_signature()
    chunk = file.sealed_rows(
        record.epoch_start,
        record.complete_position,
        anchors=(record.start_anchor_digest, record.anchor_digest),
    )
    if chunk is None or signature is None or file.watch_signature() != signature:
        raise ValueError("The local parent record no longer matches its sealed extent")
    anchors = {row.offset: (row.end, anchor_digest(row.row)) for row in chunk.rows}
    if any(
        anchors.get(row.event.start_pos if row.event.start_pos is not None else -1)
        != (row.event.end_pos, row.event.anchor_digest)
        for row in proof.rows
    ):
        raise ValueError("A staged locator does not resolve to its sealed parent anchor")


async def _verify_parent(conn: psycopg.AsyncConnection, proof: ParentProof) -> None:
    first_pos = min(row.event.start_pos for row in proof.rows if row.event.start_pos is not None)
    last_pos = max(row.event.end_pos for row in proof.rows if row.event.end_pos is not None)
    binding_ids = {r.event.binding_id for r in proof.rows}
    if len(binding_ids) != 1:
        raise ValueError("Each batch must use one parent binding")
    verified = await aquery_one(
        conn,
        _SealedRecord,
        """
        SELECT b.harness,w.locator,w.epoch_start,w.complete_position,
               w.start_anchor_digest,w.anchor_digest
        FROM runtime_record_bindings b JOIN runtime_source_watermarks w USING (binding_id)
        WHERE b.agent_id=%s AND b.epoch=%s AND b.binding_id=%s
          AND w.source_kind='record' AND w.seal_id=%s
          AND w.epoch_start<=%s AND w.complete_position>=%s
        """,
        (
            proof.agent_id,
            proof.epoch,
            next(iter(binding_ids)),
            proof.source_cut,
            first_pos,
            last_pos,
        ),
    )
    if verified is None:
        raise ValueError("Proof does not match the current B4 record cut")
    await asyncio.to_thread(_check_parent_anchors, proof, verified)


async def stage(proof: ParentProof, dsn: str) -> int:
    async with await psycopg.AsyncConnection.connect(dsn) as conn, conn.transaction():
        await conn.execute("SET TRANSACTION READ WRITE")
        role = await (await conn.execute("SELECT current_user")).fetchone()
        if role != ("meiva_timeline_staging",):
            raise ValueError("Use the isolated timeline staging role")
        marker = await (
            await conn.execute(
                "SELECT 1 FROM schema_migrations WHERE name=%s", (RUNTIME_TIMELINE_INDEX,)
            )
        ).fetchone()
        if marker is None:
            raise ValueError("Timeline index has not been explicitly expanded")
        await _verify_parent(conn, proof)
        await conn.execute(
            "INSERT INTO agent_runtime_streams (agent_id,epoch,context_id) VALUES (%s,%s,%s) "
            "ON CONFLICT DO NOTHING",
            (proof.agent_id, proof.epoch, proof.context_id),
        )
        stream = await aquery_one(
            conn,
            _StagedStream,
            "SELECT last_seq FROM agent_runtime_streams WHERE agent_id=%s AND NOT active FOR UPDATE",
            (proof.agent_id,),
        )
        if stream is None:
            raise ValueError("The stream is already active")
        event_head = await append_events(
            conn, proof.agent_id, stream.last_seq, [row.event for row in proof.rows]
        )
        retry = event_head == stream.last_seq
        if not retry and event_head - stream.last_seq != len(proof.rows):
            raise ValueError("A retry must repeat the entire original staging batch")
        for row in proof.rows:
            await _stage_alias(conn, proof.agent_id, row, retry=retry)
        if not retry:
            await conn.execute(
                "UPDATE agent_runtime_streams SET last_seq=%s WHERE agent_id=%s",
                (event_head, proof.agent_id),
            )
        await _save_proof(conn, proof, stream.last_seq, event_head)
        return event_head


async def _save_proof(
    conn: psycopg.AsyncConnection, proof: ParentProof, before: int, head: int
) -> None:
    previous = await aquery_one(
        conn,
        _SavedProof,
        "SELECT inventory_digest, source_cut, mapping_digest, first_seq "
        "FROM agent_runtime_import_proofs WHERE agent_id=%s AND epoch=%s",
        (proof.agent_id, proof.epoch),
    )
    inventory = bytes.fromhex(proof.inventory_digest)
    if previous is not None and (previous.inventory_digest, previous.source_cut) != (
        inventory,
        proof.source_cut,
    ):
        raise ValueError("Import proof changed; rebuild an unpublished staging stream")
    if head == before:
        return
    mapping = previous.mapping_digest if previous else bytes(32)
    for row in proof.rows:
        mapping = sha256(
            mapping + key_bytes(row.event.source_key) + bytes.fromhex(row.legacy_alias_digest)
        ).digest()
    await conn.execute(
        """
        INSERT INTO agent_runtime_import_proofs (
            agent_id,epoch,inventory_digest,source_cut,mapping_digest,
            first_seq,last_seq,parent_count,alias_count,gap_count,unresolved_count,result
        ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,0,0,0)
        ON CONFLICT (agent_id,epoch) DO UPDATE
        SET mapping_digest=EXCLUDED.mapping_digest,last_seq=EXCLUDED.last_seq,
            parent_count=agent_runtime_import_proofs.parent_count+EXCLUDED.parent_count,
            alias_count=agent_runtime_import_proofs.alias_count+EXCLUDED.alias_count
        """,
        (
            proof.agent_id,
            proof.epoch,
            inventory,
            proof.source_cut,
            mapping,
            previous.first_seq if previous else before + 1,
            head,
            head - before,
            head - before,
        ),
    )


async def _stage_alias(
    conn: psycopg.AsyncConnection, agent_id: int, row: ParentLocator, *, retry: bool
) -> None:
    key = key_bytes(row.event.source_key)
    digest = bytes.fromhex(row.legacy_alias_digest)
    if retry:
        original = await (
            await conn.execute(
                """
                SELECT a.alias_digest FROM agent_runtime_legacy_aliases a
                JOIN agent_runtime_events e USING (agent_id,seq)
                WHERE a.agent_id=%s AND a.namespace=1 AND e.source_key=%s
                LIMIT 2
                """,
                (agent_id, key),
            )
        ).fetchall()
        if original != [(digest,)]:
            raise ValueError("Legacy alias mapping changed; rebuild an unpublished staging stream")
        return

    inserted = await conn.execute(
        """
        INSERT INTO agent_runtime_legacy_aliases (agent_id,namespace,alias_digest,seq,quote_eligible)
        SELECT agent_id,1,%s,seq,quote_eligible FROM agent_runtime_events
        WHERE agent_id=%s AND source_key=%s
        ON CONFLICT DO NOTHING
        """,
        (digest, agent_id, key),
    )
    if inserted.rowcount != 1:
        raise ValueError("Legacy alias points to another source identity")


class _Args(argparse.Namespace):
    proof: Path
    apply: bool


def main(argv: list[str], *, dsn: str | None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare or stage one bounded batch of verified parent locators."
    )
    parser.add_argument("proof", type=Path)
    parser.add_argument("--apply", action="store_true", help="use MEIVA_TIMELINE_STAGING_DSN")
    args = _Args()
    _ = parser.parse_args(argv, namespace=args)
    with args.proof.open("rb") as proof_file:
        payload = proof_file.read(_MAX_PROOF_BYTES + 1)
    if len(payload) > _MAX_PROOF_BYTES:
        raise ValueError("Proof exceeds the bounded import budget")
    proof = ParentProof.model_validate_json(payload)
    canonical = tuple(row.legacy_alias_digest for row in proof.rows if row.event.visible)
    identical = canonical == proof.legacy_order
    print(
        f"agent={proof.agent_id} epoch={proof.epoch} parents={len(proof.rows)} "
        f"legacy={len(proof.legacy_order)} matched_order={identical} "
        f"proof_sha256={sha256(payload).hexdigest()}"
    )
    if not identical:
        return 1
    if args.apply:
        if dsn is None:
            raise ValueError("Set MEIVA_TIMELINE_STAGING_DSN before applying")
        print(f"staged_head={asyncio.run(stage(proof, dsn))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:], dsn=os.environ.get("MEIVA_TIMELINE_STAGING_DSN")))
