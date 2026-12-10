from __future__ import annotations

import json
from collections.abc import Generator
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg_pool import ConnectionPool

from base import paths
from base.db.tests.identity_rows import create_agent
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import FORWARD_MIGRATIONS, RUNTIME_TRANSFER_MARKER
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.lm.harness.antigravity.transcript.file import AntigravityRecordFile
from base.lm.harness.antigravity.transcript.input_store import (
    ROW_KEY,
    inputs_path,
    load_ledger,
    record_sent_input,
    text_sha256,
)
from base.lm.harness.registry import FileSessionRegistry, SessionRecord
from base.log.tests.log_records import LogRecords
from base.log.tests.log_records import loguru_records as loguru_records
from ops.agent_transfer.budget import WorkspaceTransferLimits
from ops.agent_transfer.bundle_plan import decode_bundle
from ops.agent_transfer.errors import WorkspaceTransferConflictError
from ops.agent_transfer.harness_transfer import apply_harness_transfer
from ops.agent_transfer.operations import export_workspace_bundle
from ops.cluster_status import ShellCleanup
from ops.rpc_schemas import WorkspaceExportRequest

_SESSION = "antigravity-session"
_LOGS = Path(".gemini/antigravity-cli/brain") / _SESSION / ".system_generated/logs"
_LIMITS = WorkspaceTransferLimits(max_files=100, max_bytes=1024 * 1024)


@pytest.fixture
def transfer_schema(db_conn: psycopg.Connection) -> Generator[None]:
    marker = next(item for item in FORWARD_MIGRATIONS if item.name == RUNTIME_TRANSFER_MARKER)
    if db_conn.execute("SELECT 1 FROM schema_migrations WHERE name=%s", (marker.name,)).fetchone():
        yield
        return
    migrations = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))
    apply_forward_sql(db_conn, marker, migrations[marker.name])
    db_conn.commit()
    try:
        yield
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute("DROP TRIGGER guard_runtime_transfer_placement ON agents_meta")
            _ = db_conn.execute("DROP FUNCTION guard_runtime_transfer_placement()")
            _ = db_conn.execute("DROP TABLE runtime_transfer_results")
            _ = db_conn.execute(
                "ALTER TABLE agents_meta DROP COLUMN transfer_revision, DROP COLUMN workspace_generation"
            )
            _ = db_conn.execute("DELETE FROM schema_migrations WHERE name=%s", (marker.name,))


def _source_record(home: Path, agent: int) -> Path:
    workspace = paths.workspace_path(home, agent)
    workspace.mkdir(parents=True)
    FileSessionRegistry(paths.harness_sessions_dir(home=home)).save(
        SessionRecord(
            agent_id=agent,
            session_id=_SESSION,
            cwd=str(workspace),
            model="m",
            created_at="2026-12-10T17:55:02Z",
            updated_at="2026-12-10T17:55:09Z",
            harness="antigravity",
            generation=1,
        )
    )
    record = home.parent / _LOGS / "transcript_full.jsonl"
    record.parent.mkdir(parents=True)
    replacement = {
        "type": "USER_INPUT",
        "status": "DONE",
        "created_at": "2026-12-10T17:55:09Z",
        "content": "<USER_REQUEST>\nsame text\n</USER_REQUEST>",
    }
    _ = record.write_text(json.dumps(replacement) + "\n")
    ledger = inputs_path(record)
    record_sent_input(
        ledger, key="legacy", min_offset=0, text_sha256=text_sha256("same text"), image_count=0
    )
    with ledger.open("a") as handle:
        _ = handle.write('{"kind":"bound","key":"legacy","offset":0}\n')
    return record


def _pending_transfer(
    conn: psycopg.Connection, agent: int, record: Path, *, history_only: bool
) -> tuple[WorkspaceExportRequest, UUID]:
    harness = "claude_code" if history_only else "antigravity"
    binding, ticket = uuid4(), uuid4().hex
    _ = conn.execute(
        "INSERT INTO agents_meta (id,status,machine,harness) VALUES (%s,'idling','source',%s)",
        (agent, harness),
    )
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,session_id,switched_by) "
        "VALUES (%s,0,'antigravity',%s,'birth')",
        (agent, _SESSION),
    )
    _ = conn.execute(
        "INSERT INTO runtime_record_bindings "
        "(binding_id,agent_id,epoch,harness,session_id,machine,placement_revision,process_generation,state) "
        "VALUES (%s,%s,0,'antigravity',%s,'source',0,1,%s)",
        (binding, agent, _SESSION, "sealed" if history_only else "active"),
    )
    empty = sha256(b"").hexdigest()
    _ = conn.execute(
        "INSERT INTO runtime_source_watermarks "
        "(binding_id,source_kind,source_identity,locator,record_revision,epoch_start,legacy_settled_cut,"
        "handoff_end,start_anchor_digest,handoff_anchor_digest,complete_position,ordinal,anchor_digest) "
        "VALUES (%s,'record',%s,%s,'r1',0,0,0,%s,%s,0,0,%s)",
        (binding, _SESSION, str(record), empty, empty, empty),
    )
    _ = conn.execute(
        "INSERT INTO runtime_record_input_bindings (binding_id,key,original_offset) VALUES (%s,'legacy',0)",
        (binding,),
    )
    _ = conn.execute(
        "INSERT INTO runtime_transfer_results "
        "(transfer_id,principal,operation_key,request_digest,agent_id,from_machine,to_machine,"
        "source_harness,source_revision,needs_seal,sealed) "
        "VALUES (%s,'test',%s,'digest',%s,'source','target',%s,0,true,true)",
        (ticket, ticket, agent, harness),
    )
    conn.commit()
    return WorkspaceExportRequest(agent_id=agent, transfer_id=ticket), binding


@pytest.mark.parametrize("history_only", [False, True], ids=["whole", "history-only"])
@pytest.mark.usefixtures("transfer_schema")
def test_export_flushes_input_revocation_before_issuing_a_bundle(
    db_conn: psycopg.Connection,
    db_url: str,
    tmp_path: Path,
    history_only: bool,
    loguru_records: LogRecords,
) -> None:
    agent = create_agent(db_conn)
    home = tmp_path / "source" / ".meiva"
    record = _source_record(home, agent)
    request, binding = _pending_transfer(db_conn, agent, record, history_only=history_only)
    assert AntigravityRecordFile(record).rows_after(0).rows[0].row.get(ROW_KEY) == "legacy"
    mirror = inputs_path(record).with_suffix(".unproven.json")
    mirror.mkdir()

    def acknowledge_shell_fence(
        agent_id: int, *, before_session_index: int, home: Path
    ) -> ShellCleanup:
        assert agent_id == agent and home.parent / _LOGS == record.parent
        assert before_session_index >= 0
        return ShellCleanup(killed=[], fenced=True)

    pool: ConnectionPool = ConnectionPool(db_url, min_size=1, max_size=1)
    with pool:
        with pytest.raises(
            WorkspaceTransferConflictError, match="remain unpublished: IsADirectoryError"
        ):
            _ = export_workspace_bundle(
                pool,
                request,
                local_machine="source",
                home=home,
                limits=_LIMITS,
                fence_shells=acknowledge_shell_fence,
            )
        [alert] = loguru_records.extras(event="antigravity_input_binding_unproven", level="WARNING")
        assert alert["agent_id"] == agent
        assert db_conn.execute(
            "SELECT pending,current_offset FROM runtime_record_input_bindings WHERE binding_id=%s",
            (binding,),
        ).fetchone() == (True, None)
        assert db_conn.execute(
            "SELECT source_digest FROM runtime_transfer_results WHERE transfer_id=%s",
            (request.transfer_id,),
        ).fetchone() == (None,)
        db_conn.commit()
        mirror.rmdir()
        stream = export_workspace_bundle(
            pool,
            request,
            local_machine="source",
            home=home,
            limits=_LIMITS,
            fence_shells=acknowledge_shell_fence,
        )
    assert db_conn.execute(
        "SELECT pending,current_offset FROM runtime_record_input_bindings WHERE binding_id=%s",
        (binding,),
    ).fetchone() == (False, None)
    manifest, _ = decode_bundle(
        stream, expected_agent_id=agent, expected_transfer_id=request.transfer_id, limits=_LIMITS
    )
    [payload] = manifest.harness_transfers
    assert payload.history_only == history_only
    target = tmp_path / "target"
    apply_harness_transfer(
        home=target / ".meiva", payload=payload, to_machine="target", user_home=target
    )
    restored = target / _LOGS / record.name
    assert restored.read_bytes() == record.read_bytes()
    assert load_ledger(inputs_path(restored)).unproven == {("legacy", 0)}
    assert AntigravityRecordFile(restored).rows_after(0).rows[0].row.get(ROW_KEY) is None
