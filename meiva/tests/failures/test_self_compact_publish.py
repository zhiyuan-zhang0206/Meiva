# meiva:note
# `meiva.self.compact` commits its summary inbound and its audit fact in one transaction over the
# database factory a root hands the context. `redis_url` is for the spawn helper, which announces
# the new agent on the live bus; compact itself publishes nothing.
from __future__ import annotations

import psycopg
import pytest
from psycopg import sql

import meiva
from base.agents.context.clients import ClientSet
from base.agents.lifecycle import SystemHalt
from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.config.service_read import ConfigAuthority
from base.db import Database
from base.db.code_version_gate import ProcessDbGate
from base.lm.catalog import ModelCatalog
from base.log.tests.log_records import loguru_records as loguru_records
from meiva.tests.fixtures.pin_agent import pin_agent


def test_compact_records_its_audit_fact_with_the_summary_inbound(
    db_conn: psycopg.Connection,
    redis_url: str,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    agent_id = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    pin_agent(
        agent_id, clients=ClientSet(database=lambda: Database.from_settings(gate=database_gate))
    )

    with pytest.raises(SystemHalt):
        meiva.self.compact("Requests: (none)\nProgress: done\n")

    rows = db_conn.execute(
        "SELECT source, attributes->>'compact_kind' FROM audit_events "
        "WHERE agent_id = %s AND event_name = 'compact'",
        (agent_id,),
    ).fetchall()
    assert rows == [("self", "summary")]


# meiva:note
# A compact whose audit fact cannot be recorded commits no summary. The fault is a real trigger on
# the audit table that rejects the `compact` row of this test's agent, so the audit write the
# compact makes inside its transaction fails the way a violated constraint does; the trigger and its
# function are dropped afterwards.
def test_compact_whose_audit_fact_cannot_be_recorded_commits_no_summary(
    db_conn: psycopg.Connection,
    redis_url: str,
    *,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    agent_id = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    pin_agent(
        agent_id, clients=ClientSet(database=lambda: Database.from_settings(gate=database_gate))
    )
    db_conn.execute(
        "CREATE FUNCTION reject_compact_audit() RETURNS trigger LANGUAGE plpgsql AS $$ "
        "BEGIN RAISE EXCEPTION 'audit write failed' USING ERRCODE = '23514'; END $$"
    )
    db_conn.execute(
        sql.SQL(
            "CREATE TRIGGER reject_compact_audit BEFORE INSERT ON audit_events "
            "FOR EACH ROW WHEN (NEW.event_name = 'compact' AND NEW.agent_id = {}) "
            "EXECUTE FUNCTION reject_compact_audit()"
        ).format(sql.Literal(agent_id))
    )
    db_conn.commit()
    try:
        with pytest.raises(psycopg.errors.CheckViolation, match="audit write failed"):
            meiva.self.compact("Requests: (none)\nProgress: done\n")
    finally:
        db_conn.rollback()
        db_conn.execute("DROP TRIGGER reject_compact_audit ON audit_events")
        db_conn.execute("DROP FUNCTION reject_compact_audit()")
        db_conn.commit()

    count = db_conn.execute(
        "SELECT count(*) FROM inbound_messages WHERE agent_id = %s AND kind = 'compact_summary'",
        (agent_id,),
    ).fetchone()
    assert count == (0,)
