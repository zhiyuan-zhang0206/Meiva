import json
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg.types.json import Jsonb

from base.db.tests.identity_rows import create_agent
from scripts.data_plane_ops.close_prior_runtime_binding import main


@pytest.mark.parametrize("binding_changed", [False, True])
def test_apply_only_closes_the_reviewed_binding_and_inbounds(
    db_url: str,
    db_conn: psycopg.Connection,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    binding_changed: bool,
) -> None:
    agent = create_agent(db_conn)
    binding = uuid4()
    marker = Jsonb({"external_attempt_epoch": 0, "external_timeline_pending": True})
    with db_conn.transaction():
        _ = db_conn.execute(
            "INSERT INTO agents_meta(id,status,machine,harness) VALUES (%s,'idling','test','meiva')",
            (agent,),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs(agent_id,seq,harness,switched_by,started_at,ended_at) "
            "VALUES (%s,0,'codex','birth',now()-interval '1 second',now()),"
            "(%s,1,'meiva','user',now(),NULL)",
            (agent, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_runtime_streams(agent_id,epoch,context_id,active) VALUES (%s,1,%s,true)",
            (agent, uuid4()),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_record_bindings(binding_id,agent_id,epoch,session_id,harness,"
            "machine,placement_revision,process_generation,state) "
            "VALUES(%s,%s,0,'old','codex','test',0,1,'active')",
            (binding, agent),
        )
        _ = db_conn.execute(
            "INSERT INTO runtime_source_watermarks(binding_id,source_kind,source_identity,locator,"
            "record_revision,epoch_start,legacy_settled_cut,handoff_end,start_anchor_digest,"
            "handoff_anchor_digest,complete_position,ordinal,anchor_digest) "
            "VALUES(%s,'record','codex:old','/missing','old',0,0,0,'zero','zero',1,1,'one')",
            (binding,),
        )
        inbound = db_conn.execute(
            "INSERT INTO inbound_messages(agent_id,content,kind,source,status,payload) "
            "VALUES(%s,'reviewed','chat','user','done',%s) RETURNING id",
            (agent, marker),
        ).fetchone()
    assert inbound is not None
    args = ["--agent", str(agent)]
    environ = {"MEIVA_DB_URL": db_url}
    assert main(args, environ) == 0
    preview = capsys.readouterr().out
    assert json.loads(preview)["inbound_ids"] == [inbound[0]]
    plan = tmp_path / "preview.json"
    _ = plan.write_text(preview)

    if binding_changed:
        with db_conn.transaction():
            _ = db_conn.execute(
                "UPDATE runtime_record_bindings SET revision=revision+1 WHERE binding_id=%s",
                (binding,),
            )
        with pytest.raises(SystemExit, match="reviewed selection changed"):
            _ = main([*args, "--apply", str(plan)], environ)
        assert db_conn.execute(
            "SELECT state FROM runtime_record_bindings WHERE binding_id=%s", (binding,)
        ).fetchone() == ("active",)
        return

    with db_conn.transaction():
        _ = db_conn.execute(
            """
            CREATE FUNCTION late_pending_inbound() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                INSERT INTO inbound_messages(agent_id,content,kind,source,status,payload)
                VALUES(NEW.agent_id,'late','chat','user','done',
                       '{"external_attempt_epoch":0,"external_timeline_pending":true}');
                RETURN NEW;
            END
            $$;
            CREATE TRIGGER late_pending_inbound AFTER UPDATE OF state ON runtime_record_bindings
                FOR EACH ROW WHEN (NEW.state='sealed') EXECUTE FUNCTION late_pending_inbound()
            """
        )
    try:
        assert main([*args, "--apply", str(plan)], environ) == 0
        assert db_conn.execute(
            "SELECT payload ? 'external_timeline_pending' FROM inbound_messages "
            "WHERE agent_id=%s ORDER BY id",
            (agent,),
        ).fetchall() == [(False,), (True,)]
    finally:
        db_conn.rollback()
        with db_conn.transaction():
            _ = db_conn.execute("DROP TRIGGER late_pending_inbound ON runtime_record_bindings")
            _ = db_conn.execute("DROP FUNCTION late_pending_inbound()")
