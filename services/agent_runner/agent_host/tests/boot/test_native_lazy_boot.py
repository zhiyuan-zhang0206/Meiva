from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import psycopg
import pytest
from psycopg.types.json import Jsonb

from base.agents.model.birth_config import (
    EXTERNAL_PREPARATION_BIRTH_VERSION,
    EXTERNAL_PREPARATION_BIRTH_VERSION_KEY,
)
from base.db.tests.identity_rows import create_agent


def _run_probe(
    unit_home: Path,
    warm: bool,
    *,
    resources: dict[str, str] | None = None,
    agent_ids: tuple[int, ...] = (),
) -> None:
    env = {key: value for key, value in os.environ.items() if not key.startswith("MEIVA_")}
    env.update(
        MEIVA_HOME=str(unit_home),
        MEIVA_CONFIG_FETCH="skip",
        MEIVA_TIMEZONE="UTC",
        MEIVA_TELEMETRY_OTLP_ENABLED="false",
    )
    if resources is not None:
        _ = (unit_home / ".env").write_text(
            "".join(f"{key}={value}\n" for key, value in resources.items()),
            encoding="utf-8",
        )
    result = subprocess.run(  # noqa: S603 — fixed argv and isolated interpreter
        [
            sys.executable,
            "-I",
            str(Path(__file__).with_name("native_lazy_probe.py")),
            str(unit_home),
            "warm" if warm else "cold",
            *(str(aid) for aid in agent_ids),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "native-warm"])
def test_host_boot_and_external_setup_leave_native_graph_alone(unit_home: Path, warm: bool) -> None:
    _run_probe(unit_home, warm)


@pytest.mark.parametrize("warm", [False, True], ids=["cold", "native-warm"])
def test_host_settles_external_restarts_without_graph_access(
    unit_home: Path, warm: bool, db_conn: psycopg.Connection, db_url: str, redis_url: str
) -> None:
    machine = "graph-free-host"
    agents: list[int] = []
    for harness, model in (
        ("codex", "gpt-6.1-sol"),
        ("claude_code", "claude-sonnet-5-5"),
        ("antigravity", "gemini-4-neon"),
    ):
        agent_id = create_agent(db_conn)
        agents.append(agent_id)
        _ = db_conn.execute(
            "INSERT INTO agents_meta (id, machine, harness, status, birth_config) "
            "VALUES (%s, %s, %s, 'idling', %s)",
            (
                agent_id,
                machine,
                harness,
                Jsonb(
                    {
                        EXTERNAL_PREPARATION_BIRTH_VERSION_KEY: EXTERNAL_PREPARATION_BIRTH_VERSION,
                        "llm_model": model,
                    }
                ),
            ),
        )
        _ = db_conn.execute(
            "INSERT INTO agent_harness_epochs (agent_id, seq, harness, switched_by) "
            "VALUES (%s, 0, %s, 'birth')",
            (agent_id, harness),
        )
        _ = db_conn.execute(
            "INSERT INTO inbound_messages (agent_id, content, kind, source) "
            "VALUES (%s, 'Restart the session', 'restart', 'user')",
            (agent_id,),
        )
    db_conn.commit()
    _run_probe(
        unit_home,
        warm,
        resources={
            "MEIVA_DB_URL": db_url,
            "MEIVA_REDIS_URL": redis_url,
            "MEIVA_MACHINE_NAME": machine,
            "MEIVA_MACHINE_SERVE_GATEWAY": "true",
            "MEIVA_MACHINE_SERVE_AGENT_RUNNER": "true",
            "MEIVA_PGBOUNCER_ENABLED": "false",
        },
        agent_ids=tuple(agents),
    )
