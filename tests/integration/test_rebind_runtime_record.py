import asyncio
import json
import subprocess
import sys
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from random import SystemRandom
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool, ConnectionPool
from pydantic import BaseModel

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.runtime_events.model import key_bytes
from base.agents.runtime_events.pending_publication import (
    pending_publications,
    resolve_pending_publications,
)
from base.agents.runtime_events.record_publication import (
    RecordPublicationBoundary,
    record_publication_start,
)
from base.api_contracts.runtime_event import RuntimeBodyState
from base.api_contracts.user_delivery import UserDeliveryMode
from base.db.tests.identity_rows import create_agent
from base.events.live.bus import EventBus
from base.lm.harness.registration import SecureRandom
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.lm.harness.session.transcript.record_file import UnreadRows, extend_jsonl_anchor
from ops.harness_timeline import read_harness_body_batch
from ops.rpc_schemas import HarnessTimelineReadRequest
from scripts.data_plane_ops.rebind_runtime_record import main
from services.agent_runner.agent_host.scheduling.record_recovery.files import probe
from services.agent_runner.agent_host.scheduling.record_recovery.host_recovery import (
    HostRecordRecovery,
)
from services.agent_runner.agent_host.scheduling.record_recovery.model import TimelinePending

_SESSION = "moved-claude-session"
_EMPTY = sha256(b"").hexdigest()
_OLD_CWD = "/home/operator/workspaces/20"
_TS = "2026-12-10T17:38:54Z"


@dataclass(frozen=True, slots=True)
class SplitFixture:
    args: list[str]
    environ: dict[str, str]
    agent: int
    binding: UUID
    home: Path
    current: Path
    original_target: bytes
    old_end: int
    old_start: int
    old_row: dict[str, object]


class Cut(BaseModel):
    position: int
    anchor_digest: str


class Split(BaseModel):
    archived: str
    archive_cut: Cut
    target_start: Cut
    target_cut: Cut


class Preview(BaseModel):
    eligible: bool
    split: Split


def _row(id: str, cwd: str, text: str) -> dict[str, object]:
    return {
        "type": "assistant",
        "uuid": id,
        "cwd": cwd,
        "timestamp": _TS,
        "message": {
            "id": id,
            "role": "assistant",
            "stop_reason": "end_turn",
            "model": "claude-fable-5-2",
            "content": [{"type": "text", "text": text}],
        },
    }


def _wire(row: dict[str, object]) -> bytes:
    return json.dumps(row).encode() + b"\n"


def _prepare(
    conn: psycopg.Connection, db_url: str, root: Path, *, damaged: bool, pending: bool
) -> SplitFixture:
    agent = create_agent(conn)
    binding, context = uuid4(), uuid4()
    home = root / ".meiva"
    home.mkdir()
    _ = (home / ".env").write_text("MEIVA_MACHINE_NAME=target\n")
    cwd = str(home / "workspaces" / str(agent))
    registry = FileSessionRegistry(home / "harness/sessions")
    registry.save(
        SessionRecord(
            agent_id=agent,
            session_id=_SESSION,
            cwd=cwd,
            model="model",
            created_at=_TS,
            updated_at=_TS,
            harness="claude_code",
            generation=7,
        )
    )
    old_row = _row("last-committed", _OLD_CWD, "Archived reply")
    prefix = _wire(_row("pending", _OLD_CWD, "Pending reply")) if pending else b""
    sealed = prefix + _wire(old_row)
    overlap = _wire(_row("unindexed", _OLD_CWD, "Earlier missing reply"))
    evidence = root / "original.jsonl"
    original = sealed + (b"\0" * 27 + b"\n" if damaged else b"") + overlap
    _ = evidence.write_bytes(original)
    current = root / "claude" / "projects" / "moved" / f"{_SESSION}.jsonl"
    current.parent.mkdir(parents=True)
    target_bytes = original.replace(_OLD_CWD.encode(), cwd.encode())
    target_bytes += _wire(_row("newest", cwd, "Latest reply"))
    _ = current.write_bytes(target_bytes)
    _seed(conn, agent, binding, context, prefix, old_row, damaged=damaged)
    args = [
        str(agent),
        "--to",
        "target",
        "--meiva-home",
        str(home),
        "--evidence",
        str(evidence),
        "--evidence-sha256",
        sha256(original).hexdigest(),
        "--old-cwd",
        _OLD_CWD,
    ]
    if damaged:
        args.extend(("--old-cut", str(len(sealed))))
    environ = {"MEIVA_DB_URL": db_url, "CLAUDE_CONFIG_DIR": str(root / "claude")}
    return SplitFixture(
        args,
        environ,
        agent,
        binding,
        home,
        current,
        target_bytes,
        len(sealed),
        len(prefix),
        old_row,
    )


def _seed(
    conn: psycopg.Connection,
    agent: int,
    binding: UUID,
    context: UUID,
    prefix: bytes,
    old_row: dict[str, object],
    *,
    damaged: bool,
) -> None:
    witness = _wire(old_row)
    sealed = prefix + witness
    old_cut = len(sealed) + int(damaged)
    anchor = (
        extend_jsonl_anchor(extend_jsonl_anchor(_EMPTY, prefix), witness)
        if prefix
        else (extend_jsonl_anchor(_EMPTY, witness))
    )
    refs = (
        [TimelinePending(0, len(prefix), sha256(prefix).hexdigest(), uuid4()).ref()]
        if prefix
        else []
    )
    ordinal = 2 if prefix else 1
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling','target','claude_code')",
            (agent,),
        )
        _ = conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,session_id,switched_by,source_start)"
            " VALUES (%s,0,'claude_code',%s,'birth',0)",
            (agent, _SESSION),
        )
        _ = conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active,last_seq)"
            " VALUES (%s,0,%s,true,1)",
            (agent, context),
        )
        _ = conn.execute(
            "INSERT INTO runtime_record_bindings(binding_id,agent_id,epoch,session_id,harness,"
            "machine,placement_revision,process_generation,state,clone_floor_ref) "
            "VALUES(%s,%s,0,%s,'claude_code','former',0,7,'active','/missing/clone.floor')",
            (binding, agent, _SESSION),
        )
        _ = conn.execute(
            "INSERT INTO runtime_source_watermarks(binding_id,source_kind,source_identity,locator,"
            "record_revision,epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
            "handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id,pending_refs) "
            "VALUES(%s,'record','claude-code:moved','/former/record.jsonl',%s,0,0,0,%s,%s,%s,%s,%s,%s,%s)",
            (
                binding,
                _SESSION,
                _EMPTY,
                _EMPTY,
                old_cut,
                ordinal,
                "0" * 64 if damaged else anchor,
                uuid4(),
                refs,
            ),
        )
        key = key_bytes(source_key(agent, "reply", "last-committed", "reply"))
        digest = bytes.fromhex(anchor_digest(old_row))
        _ = conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,"
            "visible,quote_eligible,provenance,binding_id,start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES(%s,1,0,%s,'reply',%s,%s,true,true,'provider',%s,%s,%s,0,%s)",
            (agent, context, key, digest, binding, len(prefix), len(sealed), digest),
        )
        _ = conn.execute(
            "INSERT INTO runtime_source_facts(binding_id,source_kind,fact_key,content_digest,source_offset)"
            " VALUES(%s,'record',%s,%s,%s)",
            (binding, str(len(prefix)), sha256(witness).hexdigest(), len(prefix)),
        )

    if damaged:
        _seed_damaged_index(conn, agent, binding, context, len(sealed))


def _seed_damaged_index(
    conn: psycopg.Connection, agent: int, binding: UUID, context: UUID, start: int
) -> None:
    key = key_bytes(source_key(agent, "test", "crashed reasoning", "reasoning"))
    digest = sha256(b"lost to crash").digest()
    with conn.transaction():
        _ = conn.execute(
            "INSERT INTO agent_runtime_events(agent_id,seq,epoch,context_id,kind,source_key,semantic_digest,"
            "visible,quote_eligible,provenance,binding_id,start_pos,end_pos,block_pos,anchor_digest) "
            "VALUES(%s,2,0,%s,'reasoning',%s,%s,true,false,'provider',%s,%s,%s,0,%s)",
            (agent, context, key, digest, binding, start, start + 1, digest),
        )
        _ = conn.execute("UPDATE agent_runtime_streams SET last_seq=2 WHERE agent_id=%s", (agent,))


@pytest.mark.parametrize(
    ("damaged", "pending"),
    [(False, False), (True, False), (False, True)],
    ids=["intact", "crash-nul-and-missing-floor", "pending-before-seam"],
)
def test_split_preserves_existing_stream_and_current_provider_bytes(
    db_url: str,
    db_conn: psycopg.Connection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    event_bus: EventBus,
    damaged: bool,
    pending: bool,
) -> None:
    case = _prepare(db_conn, db_url, tmp_path, damaged=damaged, pending=pending)
    args = case.args
    if damaged:
        assert main(args, case.environ) == 1
        assert not Preview.model_validate_json(capsys.readouterr().out).eligible
        assert not (case.home / "harness/record-history").exists()
        args = [
            *args,
            "--allow-unavailable-seq",
            "2",
            "--unavailable-approved-by",
            "agent:405",
            "--unavailable-reason",
            "Ubuntu crash NUL corruption",
        ]
    assert main(args, case.environ) == 0
    raw_plan = capsys.readouterr().out
    plan = Preview.model_validate_json(raw_plan)
    assert plan.eligible
    assert not (case.home / "harness/record-history").exists()
    reviewed = tmp_path / "reviewed.json"
    _ = reviewed.write_text(raw_plan)
    stamp = probe(case.current)
    assert stamp is not None
    assert main([*args, "--apply", str(reviewed)], case.environ) == 0
    assert probe(case.current) == stamp
    _assert_split(db_conn, case, plan, damaged=damaged)
    _assert_archived_body(db_url, case, plan)
    asyncio.run(_recover(db_url, case, event_bus))
    _assert_recovered(db_conn, case, expected_replies=4 if pending else 3)


async def _recover(db_url: str, case: SplitFixture, bus: EventBus) -> None:
    async with AsyncConnectionPool(
        db_url,
        connection_class=psycopg.AsyncConnection,
        min_size=1,
        max_size=2,
        kwargs={"autocommit": True},
        open=False,
    ) as pool:
        recovery = HostRecordRecovery(
            pool,
            bus,
            FileSessionRegistry(case.home / "harness/sessions"),
            home=case.home,
            environ=case.environ,
            machine="target",
            rng=SecureRandom(SystemRandom()),
            runtime_owner=uuid4(),
            delivery_mode=UserDeliveryMode.NAIVE,
        )
        await recovery.recover_once()
        await recovery.recover_once()


def _assert_recovered(
    conn: psycopg.Connection, case: SplitFixture, *, expected_replies: int
) -> None:
    rows = conn.execute(
        "SELECT e.binding_id,e.started_at,e.ended_at FROM agent_runtime_events e "
        "WHERE e.agent_id=%s AND e.kind='reply' ORDER BY e.seq",
        (case.agent,),
    ).fetchall()
    assert len(rows) == expected_replies
    assert rows[0][0] == case.binding
    assert len({row[0] for row in rows[1:]}) == 1 and rows[1][0] != case.binding
    assert conn.execute(
        "SELECT complete_position FROM runtime_source_watermarks WHERE binding_id=%s AND seal_id IS NOT NULL",
        (rows[2][0],),
    ).fetchone() == (len(case.original_target),)


def _assert_split(
    conn: psycopg.Connection, case: SplitFixture, plan: Preview, *, damaged: bool
) -> None:
    rows = conn.execute(
        "SELECT b.binding_id,b.state,b.machine,w.locator,w.epoch_start,w.complete_position,"
        "w.range_end,w.anchor_digest FROM runtime_record_bindings b JOIN runtime_source_watermarks w "
        "USING(binding_id) WHERE b.agent_id=%s ORDER BY b.state DESC",
        (case.agent,),
    ).fetchall()
    sealed, active = rows
    assert sealed[:7] == (
        case.binding,
        "sealed",
        "target",
        plan.split.archived,
        0,
        case.old_end,
        case.old_end,
    )
    assert active[1:6] == (
        "active",
        "target",
        str(case.current),
        plan.split.target_start.position,
        plan.split.target_cut.position,
    )
    assert conn.execute(
        "SELECT epoch,last_seq FROM agent_runtime_streams WHERE agent_id=%s AND active",
        (case.agent,),
    ).fetchone() == (0, 2 if damaged else 1)
    assert conn.execute(
        "SELECT attributes->>'old_machine',attributes->>'old_locator' FROM audit_events "
        "WHERE agent_id=%s AND event_name='record_binding_split'",
        (case.agent,),
    ).fetchone() == ("former", "/former/record.jsonl")
    if damaged:
        assert conn.execute(
            "SELECT seq FROM agent_runtime_events WHERE agent_id=%s AND record_body_unavailable",
            (case.agent,),
        ).fetchall() == [(2,)]
        assert conn.execute(
            "SELECT attributes->>'unavailable_approved_by',attributes->'unavailable_rows'->0->>'seq' "
            "FROM audit_events WHERE agent_id=%s AND event_name='record_binding_split'",
            (case.agent,),
        ).fetchone() == ("agent:405", "2")


def _assert_archived_body(db_url: str, case: SplitFixture, plan: Preview) -> None:
    key = source_key(case.agent, "reply", "last-committed", "reply")
    request = HarnessTimelineReadRequest.model_validate(
        {
            "agent_id": case.agent,
            "harness": "claude_code",
            "limit": 1,
            "delivery_mode": "naive",
            "explicit_visibility": False,
            "body_batch": {
                "wire_version": 1,
                "agent_id": case.agent,
                "epoch": 0,
                "harness": "claude_code",
                "session_id": _SESSION,
                "binding_id": case.binding,
                "binding_revision": 1,
                "placement_revision": 0,
                "record_revision": _SESSION,
                "floor": 0,
                "sealed_end": case.old_end,
                "seal_anchor": plan.split.archive_cut.anchor_digest,
                "locators": [
                    {
                        "seq": "1",
                        "source_key": key,
                        "start": case.old_start,
                        "end": case.old_end,
                        "block": 0,
                        "anchor": anchor_digest(case.old_row),
                    }
                ],
            },
        }
    )
    with ConnectionPool(
        db_url, connection_class=psycopg.Connection, min_size=1, max_size=1
    ) as pool:
        [body] = read_harness_body_batch(
            request,
            pool=pool,
            home=case.home,
            environ=case.environ,
            machine="target",
            unread=UnreadRows(),
        ).bodies
    assert body.body_state is RuntimeBodyState.AVAILABLE
    assert body.item is not None and body.item.payload == "Archived reply"


@pytest.mark.parametrize("confirmed", [False, True])
def test_split_preserves_publication_gate_and_archived_candidate(
    db_url: str,
    db_conn: psycopg.Connection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    confirmed: bool,
) -> None:
    case = _prepare(db_conn, db_url, tmp_path, damaged=False, pending=True)
    _seed_publication_work(db_conn, case, confirmed=confirmed)
    assert main(case.args, case.environ) == 0
    review = tmp_path / "publication-review.json"
    _ = review.write_text(capsys.readouterr().out)
    apply = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "scripts.data_plane_ops.rebind_runtime_record",
            *case.args,
            "--apply",
            str(review),
        ],
        env={**case.environ, "MEIVA_HOME": str(case.home), "MEIVA_CONFIG_FETCH": "skip"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert apply.returncode == 0, apply.stderr
    asyncio.run(_assert_publication_work(db_url, case, confirmed=confirmed))


def _seed_publication_work(
    conn: psycopg.Connection, case: SplitFixture, *, confirmed: bool
) -> None:
    key = key_bytes(source_key(case.agent, "reply", "last-committed", "reply"))
    facts = [
        ("timeline-publication-input-required", 0),
        ("timeline-submitted-input:proof-wire", 0),
        (f"timeline-publication-pending:{key.hex()}:proof-business", case.old_start),
    ]
    if confirmed:
        facts.append(("timeline-publication-input-recorded", 0))
    with conn.transaction():
        _ = conn.execute(
            "UPDATE agent_runtime_events SET block_id=%s WHERE binding_id=%s",
            (uuid4(), case.binding),
        )
        for fact, offset in facts:
            _ = conn.execute(
                "INSERT INTO runtime_source_facts(binding_id,source_kind,fact_key,content_digest,source_offset)"
                " VALUES(%s,'record',%s,%s,%s)",
                (case.binding, fact, _EMPTY, offset),
            )


async def _assert_publication_work(db_url: str, case: SplitFixture, *, confirmed: bool) -> None:
    async with await psycopg.AsyncConnection.connect(db_url) as conn:
        row = await (
            await conn.execute(
                "SELECT b.binding_id,w.legacy_settled_cut,w.complete_position "
                "FROM runtime_record_bindings b JOIN runtime_source_watermarks w USING(binding_id) "
                "WHERE b.agent_id=%s AND b.state='active'",
                (case.agent,),
            )
        ).fetchone()
        assert row is not None
        binding, floor, seam = row
        assert isinstance(binding, UUID) and isinstance(floor, int) and isinstance(seam, int)
        before = await record_publication_start(conn, binding, floor, ())
        assert before == RecordPublicationBoundary(floor if confirmed else None, admission=True)
        [candidate] = await pending_publications(conn, binding)
        assert candidate.source_binding == case.binding and candidate.start_pos == case.old_start
        boundary = await record_publication_start(
            conn, binding, floor, [(seam, "proof-wire", _EMPTY)]
        )
        assert boundary.offset == (floor if confirmed else seam)
        resolved = await resolve_pending_publications(
            conn,
            binding,
            case.agent,
            UserDeliveryMode.NAIVE,
            None,
            boundary=boundary,
        )
        assert [effect.business_key for effect in resolved.effects] == (
            ["proof-business"] if confirmed else []
        )
