import argparse
import asyncio
import json
import os
import sys
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import LiteralString
from uuid import UUID

from psycopg import AsyncConnection

from base import telemetry
from base.agents.history.transcript_timeline.record.fork_floor import read_fork_floor
from base.agents.history.transcript_timeline.record.harness import session_file
from base.agents.incarnation.write_lease import lock_owner
from base.agents.messages.envelope import validate_source
from base.clock import SYSTEM_TIMERS, Clock, ClockConfig
from base.db.rows import aquery_one
from base.host.env.dotenv_file import read_env_aliases
from base.lm.harness.registry import FileSessionRegistry
from base.lm.harness.session.transcript.record_file import (
    BLOCK_BYTES,
    MAX_BLOCK_BYTES,
    RecordReadBudgetError,
)
from base.telemetry.audit_events import prepare_event_log, record_audit_async
from scripts.data_plane_ops.rebind_evidence import (
    Evidence,
    SplitProof,
    install_archive,
    prove_split,
    publish_split,
)
from services.agent_runner.agent_host.scheduling.record_recovery.files import (
    ReadBudget,
    SourceCut,
    SourceStamp,
    SourceUnprovenError,
    pin_cuts,
    probe,
)

_SOURCE_READ = ReadBudget(max_bytes=BLOCK_BYTES, max_rows=256, max_row_bytes=MAX_BLOCK_BYTES)
_BINDING: LiteralString = """
    SELECT b.binding_id, b.revision, b.epoch, b.harness, b.session_id,
           b.machine, b.clone_floor_ref, b.process_generation, b.placement_revision,
           m.machine AS placement, m.status, s.context_id,
           w.locator, w.source_identity, w.record_revision, w.seal_id, w.ordinal,
           w.epoch_start, w.start_anchor_digest, w.handoff_end,
           w.handoff_anchor_digest, w.complete_position, w.anchor_digest, w.pending_refs, w.settled_keys
      FROM runtime_record_bindings b
      JOIN agents_meta m ON m.id=b.agent_id AND m.harness=b.harness
      JOIN agent_harness_epochs e ON (e.agent_id,e.seq)=(b.agent_id,b.epoch)
      JOIN agent_runtime_streams s ON s.agent_id=b.agent_id AND s.epoch=b.epoch AND s.active
      JOIN runtime_source_watermarks w ON w.binding_id=b.binding_id AND w.source_kind='record'
     WHERE b.agent_id=%s AND b.state='active' AND e.ended_at IS NULL
       AND (e.session_id IS NULL OR e.session_id=b.session_id)
       AND w.range_end IS NULL AND w.seal_id IS NOT NULL
       AND b.harness IN ('claude_code','codex')
       AND NOT EXISTS (
          SELECT 1 FROM runtime_source_watermarks other
          WHERE other.binding_id=b.binding_id AND other.source_kind<>'record'
       )
"""


@dataclass(frozen=True, slots=True)
class Binding:
    binding_id: UUID
    revision: int
    epoch: int
    harness: str
    session_id: str
    machine: str
    clone_floor_ref: str | None
    process_generation: int
    placement_revision: int
    placement: str
    status: str
    context_id: UUID
    locator: str
    source_identity: str
    record_revision: str
    seal_id: UUID
    ordinal: int
    epoch_start: int
    start_anchor_digest: str
    handoff_end: int
    handoff_anchor_digest: str
    complete_position: int
    anchor_digest: str
    pending_refs: list[str]
    settled_keys: list[str]


@dataclass(frozen=True, slots=True)
class AnchorCheck:
    role: str
    position: int
    expected_digest: str
    actual_digest: str | None
    ordinal: int | None
    error: str | None

    @property
    def matches(self) -> bool:
        return self.actual_digest == self.expected_digest


@dataclass(frozen=True, slots=True)
class LocalProof:
    session_id: str
    cwd: str
    process_generation: int
    transcript: str
    transcript_stamp: SourceStamp
    registry: str
    registry_stamp: SourceStamp
    fork_floor: int | None
    fork_floor_ref: str | None
    fork_floor_stamp: SourceStamp | None
    anchors: tuple[AnchorCheck, ...]
    eligible: bool


def _anchor_checks(path: Path, binding: Binding) -> tuple[AnchorCheck, ...]:
    expected = (
        ("start", binding.epoch_start, binding.start_anchor_digest),
        ("handoff", binding.handoff_end, binding.handoff_anchor_digest),
        ("complete", binding.complete_position, binding.anchor_digest),
    )
    try:
        cuts = pin_cuts(path, {pos for _, pos, _ in expected}, _SOURCE_READ)
    except (OSError, RecordReadBudgetError, SourceUnprovenError):
        return tuple(_check_one(path, role, pos, digest) for role, pos, digest in expected)
    return tuple(_checked_anchor(role, digest, cuts[pos]) for role, pos, digest in expected)


def _check_one(path: Path, role: str, pos: int, expected: str) -> AnchorCheck:
    try:
        cut = pin_cuts(path, {pos}, _SOURCE_READ)[pos]
    except (OSError, RecordReadBudgetError, SourceUnprovenError) as exc:
        return AnchorCheck(role, pos, expected, None, None, str(exc))
    return _checked_anchor(role, expected, cut)


def _checked_anchor(role: str, expected: str, cut: SourceCut) -> AnchorCheck:
    return AnchorCheck(role, cut.position, expected, cut.anchor_digest, cut.ordinal, None)


def _local_transcript(
    binding: Binding,
    environ: Mapping[str, str],
    cwd: str,
) -> tuple[Path, SourceStamp]:
    path = session_file(binding.harness, environ, Path(cwd), binding.session_id)
    if path is None or not path.is_absolute() or path.suffix != ".jsonl":
        raise SystemExit("The provider registry does not resolve to a plain local transcript")
    stamp = probe(path)
    if stamp is None:
        raise SystemExit("The provider registry does not resolve to a plain local transcript")
    return path, stamp


def _anchors_eligible(checks: tuple[AnchorCheck, ...], ordinal: int) -> bool:
    if not checks:
        return False
    return all(check.matches for check in checks) and checks[-1].ordinal == ordinal


def _local_proof(
    agent: int,
    binding: Binding,
    *,
    registry: FileSessionRegistry,
    environ: Mapping[str, str],
    skip_anchors: bool = False,
) -> LocalProof:
    registry_path = registry.path(agent, binding.harness)
    registry_stamp = probe(registry_path)
    record = registry.load(agent, harness=binding.harness)
    if record is None or registry_stamp is None or record.session_id != binding.session_id:
        raise SystemExit("The local registry does not name the bound provider session")
    path, stamp = _local_transcript(binding, environ, record.cwd)
    floor_path = registry_path.with_suffix(".floor")
    floor_stamp = probe(floor_path)
    floor = read_fork_floor(floor_path, session_id=binding.session_id)
    floor_matches = (
        floor_stamp is None
        if binding.clone_floor_ref is None
        else floor is not None and 0 <= floor <= binding.epoch_start
    )
    checks = () if skip_anchors else _anchor_checks(path, binding)
    return LocalProof(
        record.session_id,
        record.cwd,
        record.generation,
        str(path),
        stamp,
        str(registry_path),
        registry_stamp,
        floor,
        str(floor_path) if binding.clone_floor_ref is not None else None,
        floor_stamp,
        checks,
        skip_anchors or (floor_matches and _anchors_eligible(checks, binding.ordinal)),
    )


@dataclass(frozen=True, slots=True)
class Plan:
    agent_id: int
    target: str
    binding: Binding
    local: LocalProof
    split: SplitProof | None
    unavailable_approved_by: str | None
    unavailable_reason: str | None
    eligible: bool

    def to_json(self) -> str:
        return json.dumps(asdict(self), default=str, indent=2)


def _verify_file_stamps(local: LocalProof) -> bool:
    return (
        probe(Path(local.transcript)) == local.transcript_stamp
        and probe(Path(local.registry)) == local.registry_stamp
        and probe(Path(local.registry).with_suffix(".floor")) == local.fork_floor_stamp
    )


async def _require_transfer_idle(conn: AsyncConnection, agent_id: int) -> None:
    row = await (
        await conn.execute("SELECT to_regclass('public.runtime_transfer_results')")
    ).fetchone()
    if row is None or row[0] is None:
        return
    transferring = await (
        await conn.execute(
            """
            SELECT 1 FROM runtime_transfer_results t JOIN agents_meta m ON t.agent_id=m.id
            WHERE t.agent_id=%s AND (t.state='PREPARED' OR t.action IS NOT NULL
               OR (t.transfer_id=m.workspace_generation AND NOT t.launched))
            LIMIT 1
            """,
            (agent_id,),
        )
    ).fetchone()
    if transferring is not None:
        raise SystemExit("Agent transfer has not released runtime admission")


async def _apply(conn: AsyncConnection, plan: Plan) -> telemetry.Event:
    _ = await conn.execute("SET LOCAL lock_timeout = '500ms'")
    owner = await lock_owner(conn, plan.agent_id)
    if owner is None or owner.machine != plan.target or owner.status != "idling":
        raise SystemExit("The agent is no longer idle on the target")
    await _require_transfer_idle(conn, plan.agent_id)
    binding = await aquery_one(conn, Binding, _BINDING + " FOR UPDATE OF b,w", (plan.agent_id,))
    if binding is None or binding != plan.binding or not _verify_file_stamps(plan.local):
        raise SystemExit("The reviewed binding or file identity changed")
    if plan.split is not None:
        return await _apply_split(conn, plan, plan.split)
    event = await record_audit_async(
        conn,
        prepare_event_log(
            event_type="record_binding_rebound",
            agent_id=plan.agent_id,
            source="system",
            machine_reader=lambda: plan.target,
            payload={
                "binding_id": str(binding.binding_id),
                "epoch": binding.epoch,
                "old_machine": binding.machine,
                "old_locator": binding.locator,
                "old_revision": binding.revision,
                "old_clone_floor_ref": binding.clone_floor_ref,
                "new_machine": plan.target,
                "new_locator": plan.local.transcript,
                "new_revision": binding.revision + 1,
                "new_clone_floor_ref": plan.local.fork_floor_ref,
            },
        ),
    )
    _ = await conn.execute(
        "UPDATE runtime_record_bindings SET machine=%s, clone_floor_ref=%s, revision=revision+1, "
        "interest=true, next_check_at=statement_timestamp() WHERE binding_id=%s",
        (plan.target, plan.local.fork_floor_ref, binding.binding_id),
    )
    _ = await conn.execute(
        "UPDATE runtime_source_watermarks SET locator=%s "
        "WHERE binding_id=%s AND source_kind='record'",
        (plan.local.transcript, binding.binding_id),
    )
    return event


@dataclass(frozen=True, slots=True)
class SplitIds:
    new_binding: UUID
    archive_seal: UUID


async def _apply_split(conn: AsyncConnection, plan: Plan, proof: SplitProof) -> telemetry.Event:
    binding = plan.binding
    ids = await aquery_one(
        conn, SplitIds, "SELECT gen_random_uuid() AS new_binding, gen_random_uuid() AS archive_seal"
    )
    if ids is None:
        raise RuntimeError("Could not allocate split binding identities")
    event = await record_audit_async(
        conn,
        prepare_event_log(
            event_type="record_binding_split",
            agent_id=plan.agent_id,
            source="system",
            machine_reader=lambda: plan.target,
            payload={
                "binding_id": str(binding.binding_id),
                "epoch": binding.epoch,
                "old_machine": binding.machine,
                "old_locator": binding.locator,
                "old_revision": binding.revision,
                "old_source_identity": binding.source_identity,
                "old_clone_floor_ref": binding.clone_floor_ref,
                "old_complete_position": binding.complete_position,
                "old_ordinal": binding.ordinal,
                "old_anchor_digest": binding.anchor_digest,
                "old_seal_id": str(binding.seal_id),
                "archive_locator": proof.archived,
                "archive_sha256": proof.sha256,
                "archive_cut": proof.archive_cut.position,
                "archive_anchor_digest": proof.archive_cut.anchor_digest,
                "archive_seal_id": str(ids.archive_seal),
                "new_binding_id": str(ids.new_binding),
                "new_machine": plan.target,
                "new_locator": plan.local.transcript,
                "new_cut": proof.target_cut.position,
                "new_anchor_digest": proof.target_cut.anchor_digest,
                "seam_uuid": proof.seam.uuid,
                "pending_rows": len(proof.pending_refs),
                "unavailable_rows": [asdict(row) for row in proof.unavailable],
                "unavailable_approved_by": plan.unavailable_approved_by,
                "unavailable_reason": plan.unavailable_reason,
            },
        ),
    )
    await publish_split(
        conn,
        agent=plan.agent_id,
        binding=binding,
        proof=proof,
        target=plan.target,
        transcript=plan.local.transcript,
        placement_revision=binding.placement_revision,
        process_generation=plan.local.process_generation,
        settled_keys=binding.settled_keys,
        new_binding=ids.new_binding,
        archive_seal=ids.archive_seal,
    )
    return event


def _loss_approved(
    split: SplitProof | None,
    allowed: frozenset[int],
    approved_by: str | None,
    reason: str | None,
) -> bool:
    if split is None or not split.unavailable:
        return not allowed
    return (
        bool(approved_by and reason)
        and frozenset(row.seq for row in split.unavailable) == allowed
        and all(
            row.kind in ("input", "reasoning", "tool_call", "tool_result")
            for row in split.unavailable
        )
    )


async def _make_plan(
    conn: AsyncConnection,
    agent: int,
    target: str,
    *,
    registry: FileSessionRegistry,
    environ: Mapping[str, str],
    evidence: Evidence | None,
    allowed_unavailable: frozenset[int],
    approved_by: str | None,
    unavailable_reason: str | None,
) -> Plan:
    binding = await aquery_one(conn, Binding, _BINDING, (agent,))
    if binding is None or binding.placement != target or binding.status != "idling":
        raise SystemExit("Expected an idle agent on the target with a sealed active JSONL binding")
    if evidence is not None and (binding.harness != "claude_code" or binding.machine == target):
        raise SystemExit("A split requires a Claude Code binding from another machine")
    local = _local_proof(
        agent,
        binding,
        registry=registry,
        environ=environ,
        skip_anchors=evidence is not None,
    )
    split = None
    if evidence is not None:
        split = await prove_split(
            conn,
            binding,
            evidence,
            current=Path(local.transcript),
            new_cwd=local.cwd,
            home=registry.root.parent.parent,
            budget=_SOURCE_READ,
        )
    return Plan(
        agent,
        target,
        binding,
        local,
        split,
        approved_by,
        unavailable_reason,
        local.eligible
        and _loss_approved(split, allowed_unavailable, approved_by, unavailable_reason),
    )


async def run(
    dsn: str,
    agent: int,
    target: str,
    *,
    registry: FileSessionRegistry,
    environ: Mapping[str, str],
    reviewed: object | None,
    evidence: Evidence | None = None,
    allowed_unavailable: frozenset[int] = frozenset(),
    approved_by: str | None = None,
    unavailable_reason: str | None = None,
) -> int:
    async with await AsyncConnection.connect(dsn, autocommit=True) as conn:
        await _require_transfer_idle(conn, agent)
        plan = await _make_plan(
            conn,
            agent,
            target,
            registry=registry,
            environ=environ,
            evidence=evidence,
            allowed_unavailable=allowed_unavailable,
            approved_by=approved_by,
            unavailable_reason=unavailable_reason,
        )
        binding, local, split = plan.binding, plan.local, plan.split
        print(plan.to_json())
        if not plan.eligible:
            return 1
        if binding.machine == target and binding.locator == local.transcript:
            return 0
        if reviewed is None:
            return 0
        if reviewed != json.loads(plan.to_json()):
            raise SystemExit("The reviewed plan changed")
        if split is not None:
            install_archive(split, binding.session_id)
        async with conn.transaction():
            event = await _apply(conn, plan)
    telemetry.emit_prepared(event)
    return 0


class _Args(argparse.Namespace):
    agent: int
    to: str
    meiva_home: Path
    apply: Path | None
    evidence: Path | None
    evidence_sha256: str | None
    old_cwd: str | None
    old_cut: int | None
    allow_unavailable_seq: list[int]
    unavailable_approved_by: str | None
    unavailable_reason: str | None


def _parse_evidence(parser: argparse.ArgumentParser, args: _Args) -> Evidence | None:
    evidence = None
    if args.evidence is not None:
        if not args.evidence.is_absolute() or not args.evidence_sha256 or not args.old_cwd:
            parser.error("--evidence requires an absolute path, --evidence-sha256 and --old-cwd")
        evidence = Evidence(args.evidence, args.evidence_sha256, args.old_cwd, args.old_cut)
    elif args.evidence_sha256 or args.old_cwd or args.old_cut is not None:
        parser.error("Evidence proof arguments require --evidence")
    if args.allow_unavailable_seq and not (
        args.unavailable_approved_by and args.unavailable_reason and evidence
    ):
        parser.error("Unavailable event exceptions require split evidence, approval and reason")
    if args.unavailable_approved_by:
        validate_source(args.unavailable_approved_by)
    return evidence


def main(argv: Sequence[str], environ: Mapping[str, str]) -> int:
    parser = argparse.ArgumentParser(
        description="Preview or apply a verified active record rebind."
    )
    _ = parser.add_argument("agent", type=int)
    _ = parser.add_argument("--to", required=True)
    _ = parser.add_argument("--meiva-home", required=True, type=Path)
    mode = parser.add_mutually_exclusive_group()
    _ = mode.add_argument(
        "--dry-run", action="store_true", help="Preview checks without writes (default)"
    )
    _ = mode.add_argument("--apply", type=Path, help="Apply the saved default dry-run JSON")
    _ = parser.add_argument(
        "--evidence", type=Path, help="Split using original Claude transcript bytes"
    )
    _ = parser.add_argument("--evidence-sha256")
    _ = parser.add_argument("--old-cwd")
    _ = parser.add_argument("--old-cut", type=int, help="Earlier cut with a committed row witness")
    _ = parser.add_argument("--allow-unavailable-seq", action="append", type=int, default=[])
    _ = parser.add_argument("--unavailable-approved-by")
    _ = parser.add_argument("--unavailable-reason")
    args = parser.parse_args(argv, namespace=_Args())
    if not args.meiva_home.is_absolute():
        parser.error("--meiva-home must be an absolute path on the target")
    if read_env_aliases(args.meiva_home / ".env").get("MEIVA_MACHINE_NAME") != args.to:
        parser.error("--to must match MEIVA_MACHINE_NAME in the target home's .env")
    dsn = environ.get("MEIVA_DB_URL")
    if not dsn:
        parser.error("Set MEIVA_DB_URL to the data-plane DSN")
    evidence = _parse_evidence(parser, args)
    reviewed = json.loads(args.apply.read_text()) if args.apply is not None else None
    return asyncio.run(
        run(
            dsn,
            args.agent,
            args.to,
            registry=FileSessionRegistry(args.meiva_home / "harness" / "sessions"),
            environ=environ,
            reviewed=reviewed,
            evidence=evidence,
            allowed_unavailable=frozenset(args.allow_unavailable_seq),
            approved_by=args.unavailable_approved_by,
            unavailable_reason=args.unavailable_reason,
        )
    )


if __name__ == "__main__":
    telemetry.bind_process_clock(
        Clock(
            ClockConfig(
                timezone="UTC", authoritative_timezone=None, message_timestamp_weekday=False
            ),
            timers=SYSTEM_TIMERS,
        ).now
    )
    raise SystemExit(main(sys.argv[1:], dict(os.environ)))
