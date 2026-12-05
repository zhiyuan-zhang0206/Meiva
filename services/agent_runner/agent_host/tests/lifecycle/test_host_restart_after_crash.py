import asyncio
import json
import os
import signal
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from psycopg_pool import AsyncConnectionPool

from agent.ownership.boot_recovery import recover_interrupted_turns_at_start
from base.agents.runtime_events.boundaries import dangling_turns, turn_event
from base.agents.runtime_events.model import SealBatch, UntimedRecoveredEvent
from base.agents.runtime_events.store import append_runtime_batch_locked
from base.cluster.machine import MachineIdentityReader
from base.cluster.machine.tests.identity import machine_identity as machine_identity
from base.db import create_agent
from services.agent_runner.agent_host.scheduling.pending_wakes import scan_rows


def _agent_on(conn: psycopg.Connection[Any], *, machine_name: str) -> int:
    agent_id = create_agent(conn)
    conn.execute(
        "INSERT INTO agents_meta(id,status,machine) VALUES(%s,'idling',%s)",
        (agent_id, machine_name),
    )
    conn.commit()
    return agent_id


async def test_boot_settles_only_this_machines_running_rows(
    db_conn: psycopg.Connection[Any],
    aops_pool: AsyncConnectionPool[Any],
    machine_identity: MachineIdentityReader,
) -> None:
    local = machine_identity.name()
    running_here = _agent_on(db_conn, machine_name=local)
    closed_here = _agent_on(db_conn, machine_name=local)
    running_elsewhere = _agent_on(db_conn, machine_name="another-machine")
    idling_here = _agent_on(db_conn, machine_name=local)
    hidden_here = _agent_on(db_conn, machine_name=local)
    db_conn.execute(
        "UPDATE agents_meta SET status='running', last_admission_at=now() WHERE id IN (%s,%s,%s)",
        (running_here, closed_here, running_elsewhere),
    )
    db_conn.execute(
        "INSERT INTO inbound_messages(agent_id,kind,source,content,payload,status,claimed_at) "
        "VALUES (%s,'system_note','system:restart','earlier',"
        '\'{"note_tag":"lifecycle_restart","passive":true}\'), '
        "(%s,'terminate','user','stop',NULL,'done',now())",
        (running_here, closed_here),
    )
    db_conn.execute("UPDATE agents_meta SET display_to_user=FALSE WHERE id=%s", (hidden_here,))
    db_conn.commit()

    assert await recover_interrupted_turns_at_start(aops_pool, local) == [
        running_here,
        closed_here,
    ]

    rows = db_conn.execute(
        "SELECT id,status FROM agents_meta WHERE id IN (%s,%s,%s,%s,%s) ORDER BY id",
        (running_here, closed_here, running_elsewhere, idling_here, hidden_here),
