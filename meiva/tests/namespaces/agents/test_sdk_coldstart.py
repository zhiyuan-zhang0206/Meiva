from __future__ import annotations

import base64
import json
import os
import secrets
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import psycopg

from base.agents.tests.units import spawn_agent
from base.cluster.machine import MachineIdentityReader
from base.config.service_read import ConfigAuthority
from base.db.code_version_gate import ProcessDbGate
from base.lm.catalog import ModelCatalog
from meiva.self.harness.registration import HarnessRegistration, handle_digest
from meiva.self.harness.store import FileRegistrationStore

_REPO_ROOT = Path(__file__).resolve().parents[4]
_PROBE = Path(__file__).with_name("coldstart_probe.py")

_CLEAN_ENV_STRIP = frozenset(
    {
        "MEIVA_AGENT_ID",
        "MEIVA_PROCESS_PROFILE",
        "MEIVA_EXEC_REQUEST_FILE",
        "MEIVA_EXEC_RESULT_FILE",
        "MEIVA_EXEC_TIMEOUT_S",
        "MEIVA_TURN_ID",
        "MEIVA_SESSION_ID",
        "MEIVA_LOG_DIR",
        "MEIVA_AGENT_LABEL",
        "MEIVA_AGENT_DIR",
        "MEIVA_HARNESS_HANDLE",
    }
)


def _handle() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode()


def _run_probe(
    mode: str,
    target_id: int,
    *,
    home: Path,
    handle: str | None = None,
    extra_env: dict[str, str] | None = None,
) -> dict[str, Any]:
    env = {key: value for key, value in os.environ.items() if key not in _CLEAN_ENV_STRIP}
    env["MEIVA_HOME"] = str(home)
    env["MEIVA_CONFIG_FETCH"] = "skip"
    if handle is not None:
        env["MEIVA_HARNESS_HANDLE"] = handle
    if extra_env:
        env.update(extra_env)
    proc = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            "-B",
            "-X",
            "utf8",
            str(_PROBE),
            str(_REPO_ROOT),
            mode,
            str(target_id),
        ],
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr[-3000:]
    line = next(line for line in proc.stdout.splitlines() if line.startswith("REPORT "))
    return cast("dict[str, Any]", json.loads(line.removeprefix("REPORT ")))


def test_cold_harness_attaches_on_config_authority_and_shell_capture_needs_the_host(
    tmp_path: Path,
    db_conn: psycopg.Connection[Any],
    db_url: str,
    redis_url: str,
    model_catalog: ModelCatalog,
    config_authority: ConfigAuthority,
    database_gate: ProcessDbGate,
    machine_identity: MachineIdentityReader,
) -> None:
    del db_conn
    agent_id = spawn_agent(
        catalog=model_catalog,
        authority=config_authority,
        database_gate=database_gate,
        machine=machine_identity,
    )
    home = tmp_path / "home"
    home.mkdir()
    handle = _handle()
    store = FileRegistrationStore(home / "harness" / "registrations")
    store.save(
        HarnessRegistration(
            agent_id=agent_id,
            harness="codex",
            external_session_id="sess-config-coldstart",
            machine=machine_identity.name(),
            controller_pid=os.getpid(),
            handle_sha256=handle_digest(handle),
            created_at=datetime.now(UTC).isoformat(),
            expires_at=(datetime.now(UTC) + timedelta(minutes=10)).isoformat(),
        )
    )

    overrides = {
        "MEIVA_DB_URL": db_url,
        "MEIVA_REDIS_URL": redis_url,
        "MEIVA_GATEWAY_URL": "http://127.0.0.1:1",
        "MEIVA_CLUSTER_SECRET": "fixture-coldstart-secret",
        "MEIVA_MACHINE_NAME": machine_identity.name(),
        "MEIVA_SHELL_CAPTURE_DEFAULT_LINES": "170",
    }
    _ = (home / ".env").write_text(
        "".join(f"{key}={value}\n" for key, value in overrides.items()), encoding="utf-8"
    )
    authority_report = _run_probe(
        "config_authority", agent_id, home=home, handle=handle, extra_env=overrides
    )
    capture_report = _run_probe("capture_error", 1, home=home, handle=handle, extra_env=overrides)

    assert authority_report["installed_at_import"] is False
    assert authority_report["installed_after"] is True
    assert authority_report["default_lines"] == 170

    assert capture_report["installed_at_import"] is False
    assert capture_report["error"] == "RuntimeError"
    assert "no agent host connection" in capture_report["message"]
    assert "ConfigAuthority" not in capture_report["message"]


def test_cold_unbound_process_shell_capture_omitting_lines_refuses_without_the_host(
    tmp_path: Path,
) -> None:
    report = _run_probe("capture_error", 1, home=tmp_path)
    assert report["installed_at_import"] is False
    assert report["error"] == "RuntimeError"
    assert (
        "Cannot use shell sessions: this process has no agent host connection" in report["message"]
    )
