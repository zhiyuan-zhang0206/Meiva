import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import LiteralString, cast
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from base.agents.history.runtime_locators import anchor_digest, source_key
from base.agents.runtime_events.model import IndexedEvent
from base.api_contracts.runtime_event import RuntimeEventKind, RuntimeProvenance
from base.deploy.schema.tests.migration_support import SCHEMA_SQL, throwaway_database
from base.lm.harness.session.transcript.record_file import extend_jsonl_anchor
from scripts.data_plane_ops.stage_runtime_timeline import ParentLocator, ParentProof, stage


def _sealed_parent(conn: psycopg.Connection, record: Path) -> ParentProof:
    row: dict[str, object] = {
        "type": "response_item",
        "payload": {"role": "assistant", "content": []},
    }
    line = (json.dumps(row) + "\n").encode()
    record.write_bytes(line)
    empty, binding, seal, context = "0" * 64, uuid4(), uuid4(), uuid4()
    agent = conn.execute("INSERT INTO agents DEFAULT VALUES RETURNING id").fetchone()
    assert agent is not None
    aid = int(agent[0])
    conn.execute(
        "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by) VALUES (%s,0,'codex','birth')",
        (aid,),
    )
    conn.execute(
        "INSERT INTO runtime_record_bindings(binding_id,agent_id,epoch,session_id,harness,machine,"
        "placement_revision,process_generation,state) VALUES (%s,%s,0,'session','codex','local',0,1,'active')",
        (binding, aid),
    )
    conn.execute(
        "INSERT INTO runtime_source_watermarks (binding_id,source_kind,source_identity,locator,"
        "record_revision,epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
        "handoff_anchor_digest,complete_position,ordinal,anchor_digest,seal_id) "
        "VALUES (%s,'record','parent',%s,'revision',0,0,0,%s,%s,%s,1,%s,%s)",
        (binding, str(record), empty, empty, len(line), extend_jsonl_anchor(empty, line), seal),
    )
    ts = datetime(2026, 12, 4, 5, 0, tzinfo=UTC)
    event = IndexedEvent(
        epoch=0,
        context_id=context,
        kind=RuntimeEventKind.REPLY,
        source_key=source_key(aid, "test", "entity", "reply"),
        semantic_digest=anchor_digest(row),
        provenance=RuntimeProvenance.PROVIDER,
        visible=True,
        quote_eligible=True,
        started_at=ts,
        ended_at=ts,
        binding_id=binding,
        start_pos=0,
        end_pos=len(line),
        block_pos=0,
        anchor_digest=anchor_digest(row),
    )
    return ParentProof(
        agent_id=aid,
        epoch=0,
        context_id=context,
        source_cut=seal,
        inventory_digest=empty,
        rows=(ParentLocator(event=event, legacy_alias_digest=empty),),
        legacy_order=(empty,),
    )


def _counts(conn: psycopg.Connection, agent_id: int) -> tuple[object, ...] | None:
    return conn.execute(
        "SELECT s.last_seq,p.parent_count,p.alias_count,p.mapping_digest, "
        "ARRAY(SELECT a.alias_digest FROM agent_runtime_legacy_aliases a "
        "WHERE a.agent_id=s.agent_id ORDER BY a.alias_digest) "
        "FROM agent_runtime_streams s JOIN agent_runtime_import_proofs p USING(agent_id) "
        "WHERE s.agent_id=%s",
        (agent_id,),
    ).fetchone()


def test_staging_retry_requires_the_original_alias_mapping(db_url: str, tmp_path: Path) -> None:
    _ = db_url
    with (
        throwaway_database("staging_alias") as url,
        psycopg.connect(url, autocommit=True) as conn,
    ):
        conn.execute("CREATE ROLE meiva_timeline_staging NOLOGIN")
        conn.execute(cast(LiteralString, SCHEMA_SQL.read_text()))
        proof = _sealed_parent(conn, tmp_path / "sealed.jsonl")
        dsn = make_conninfo(url, options="-c role=meiva_timeline_staging")
        assert asyncio.run(stage(proof, dsn)) == 1
        before = _counts(conn, proof.agent_id)
        assert before is not None and before[:3] == (1, 1, 1) and before[4] == [bytes(32)]
        assert asyncio.run(stage(proof, dsn)) == 1
        replacement = "1" * 64
        changed = proof.model_copy(
            update={
                "rows": (
                    ParentLocator(event=proof.rows[0].event, legacy_alias_digest=replacement),
                ),
                "legacy_order": (replacement,),
            }
        )
        with pytest.raises(ValueError, match="alias"):
            asyncio.run(stage(changed, dsn))
        assert _counts(conn, proof.agent_id) == before
        assert asyncio.run(stage(proof, dsn)) == 1
