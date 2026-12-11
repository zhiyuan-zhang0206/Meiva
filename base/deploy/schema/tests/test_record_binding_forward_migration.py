from uuid import UUID, uuid4

import psycopg
import pytest

from base.db.tests.identity_rows import create_agent
from base.deploy.schema.forward_apply import apply_forward_sql
from base.deploy.schema.forward_markers import (
    FORWARD_MIGRATIONS,
    RUNTIME_PUBLICATION_FEED_INDEX,
    RUNTIME_PUBLICATION_REFERENCE,
    RUNTIME_TIMELINE_INDEX,
    RUNTIME_USAGE_RECEIPTS,
)
from base.deploy.schema.migration_errors import MigrationFailed
from base.deploy.schema.migration_layout import MIGRATIONS_DIR, list_migration_files
from base.deploy.schema.migrations import (
    applied_migration_names,
    apply_pending_migrations,
    check_schema_version,
)


def test_dequeue_migration_preserves_only_unannounced_refreshes(
    db_conn: psycopg.Connection,
) -> None:
    agent = create_agent(db_conn)
    marker = next(m for m in FORWARD_MIGRATIONS if m.name.endswith("_runtime-record-bindings"))
    assert marker.compatible_release == "8ff7f242b82ac8ff172a3026a637f1d13b2463af"
    dequeue = "20261205T081400_dequeue-record-refresh-intents"
    input_locations = "20261210T211700_record-input-bindings"
    observation = "20261210T222230_retryable-scan-observation"
    offset_index = next(
        m for m in FORWARD_MIGRATIONS if m.name.endswith("_runtime-source-facts-offset-index")
    )
    assert {
        marker.name,
        dequeue,
        input_locations,
        observation,
        offset_index.name,
    } <= applied_migration_names(db_conn)
    _ = db_conn.execute("DROP TABLE agent_runtime_usage_receipts")
    _ = db_conn.execute("DROP FUNCTION guard_runtime_usage_receipt()")
    _ = db_conn.execute(
        "DROP TABLE agent_runtime_streams, agent_runtime_events, agent_runtime_legacy_aliases, "
        "agent_runtime_import_proofs, agent_runtime_effect_cursors, agent_runtime_effects CASCADE"
    )
    _ = db_conn.execute("ALTER TABLE agent_publications DROP COLUMN runtime_source_key")
    _ = db_conn.execute(
        "DELETE FROM schema_migrations WHERE name=ANY(%s)",
        (
            [
                RUNTIME_TIMELINE_INDEX,
                RUNTIME_PUBLICATION_REFERENCE,
                RUNTIME_PUBLICATION_FEED_INDEX,
                RUNTIME_USAGE_RECEIPTS,
                "20261204T125900_runtime-record-usage-pending",
                marker.name,
                dequeue,
                input_locations,
                observation,
                offset_index.name,
            ],
        ),
    )
    _ = db_conn.execute(
        "DROP TABLE public.runtime_record_input_bindings, public.runtime_record_usage_pending, "
        "public.runtime_record_refresh_intents, "
        "public.runtime_source_facts, public.runtime_source_seals, "
        "public.runtime_source_watermarks, public.runtime_record_bindings"
    )
    migration = dict(list_migration_files(migrations_dir=MIGRATIONS_DIR))[marker.name]
    apply_forward_sql(db_conn, marker, migration)
    binding = _stage_legacy_refreshes(db_conn, agent)

    assert {dequeue, input_locations, observation} <= set(
        apply_pending_migrations(
            db_conn,
            machine_name=lambda: "test-runner",
            migrations_dir=MIGRATIONS_DIR,
            home=MIGRATIONS_DIR.parent,
        )
    )
    check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)
    assert offset_index.name not in applied_migration_names(db_conn)
    assert db_conn.execute(
        "SELECT source_key FROM runtime_record_refresh_intents WHERE binding_id=%s", (binding,)
    ).fetchall() == [("pending",)]
    assert db_conn.execute(
        "SELECT to_regclass('public.runtime_record_refresh_intents_pending_idx')"
    ).fetchone() == (None,)
    assert (
        db_conn.execute(
            "SELECT 1 FROM pg_attribute "
            "WHERE attrelid='public.runtime_record_refresh_intents'::regclass "
            "AND attname='announced_at' AND NOT attisdropped"
        ).fetchone()
        is None
    )

    _ = db_conn.execute("DROP INDEX public.runtime_record_bindings_interest_idx")
    with pytest.raises(MigrationFailed, match=f"Schema contract failed.*{marker.name}"):
        check_schema_version(db_conn, migrations_dir=MIGRATIONS_DIR)


def _stage_legacy_refreshes(conn: psycopg.Connection, agent: int) -> UUID:
    binding = uuid4()
    _ = conn.execute(
        "INSERT INTO agent_harness_epochs (agent_id,seq,harness,switched_by) "
        "VALUES (%s,0,'codex','birth') ON CONFLICT (agent_id,seq) DO NOTHING",
        (agent,),
    )
    _ = conn.execute(
        "INSERT INTO runtime_record_bindings "
        "(binding_id,agent_id,epoch,harness,machine,placement_revision,process_generation,state) "
        "VALUES (%s,%s,0,'codex','test-runner',0,0,'launch_pending')",
        (binding, agent),
    )
    _ = conn.execute(
        "INSERT INTO runtime_source_watermarks "
        "(binding_id,source_kind,source_identity,locator,record_revision,epoch_start,"
        "legacy_settled_cut,handoff_end,start_anchor_digest,handoff_anchor_digest,"
        "complete_position,ordinal,anchor_digest) "
        "VALUES (%s,'record','session','record.jsonl','0',0,0,0,'','',0,0,'')",
        (binding,),
    )
    _ = conn.execute(
        "INSERT INTO runtime_record_refresh_intents "
        "(binding_id,source_kind,source_key,announced_at) "
        "VALUES (%s,'record','announced',now()), (%s,'record','pending',NULL)",
        (binding, binding),
    )
    return binding
