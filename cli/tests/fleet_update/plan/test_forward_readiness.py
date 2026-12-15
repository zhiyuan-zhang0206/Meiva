import os
import sys
from pathlib import Path

import psycopg
import pytest

from base.host.db_authority.unit import UnitIdentity
from base.host.net.tests.local_http import serve_json
from base.host.tests.short_tmp import short_tmp as short_tmp
from base.native_process.root_control.tests.status_root import serve
from base.paths import repo_root
from cli.fleet_update.probes.forward_readiness import UnitProof, forward_issues, registered_units
from cli.fleet_update.probes.forward_unit import PROOF_PREFIX
from cli.tests.fleet_update.fleet_update_cluster import run_host_shell


def test_forward_readiness_certifies_each_registered_home(db_conn: psycopg.Connection) -> None:
    _ = db_conn.execute("INSERT INTO machines (name) VALUES ('joint-host')")
    _ = db_conn.execute(
        "INSERT INTO machine_units (machine_name, home, serve_gateway, serve_agent_runner) "
        "VALUES ('joint-host', '/gateway', true, false), ('joint-host', '/runner', false, true)"
    )
    units = registered_units(db_conn)
    gateway = UnitProof(
        unit=UnitIdentity(machine="joint-host", home="/gateway"),
        roles=["gateway"],
        checkout="compatible",
        writers={"meiva-root": "compatible", "gateway": "compatible", "labeler": "later"},
    )
    runner = UnitProof(
        unit=UnitIdentity(machine="joint-host", home="/runner"),
        roles=["agent-runner"],
        checkout="compatible",
        writers={"meiva-root": "compatible", "ops": "later", "agent-host": "compatible"},
    )

    def issues(*proofs: UnitProof) -> list[str]:
        return forward_issues(units, proofs, compatible=lambda sha: sha in {"compatible", "later"})

    assert len(units) == 2
    assert issues(runner) == ["joint-host:/gateway: missing live process proof"]
    assert issues(
        gateway.model_copy(update={"writers": {**gateway.writers, "gateway": "old"}}), runner
    ) == ["joint-host:/gateway/gateway: incompatible running release old"]
    assert issues(
        gateway.model_copy(update={"writers": {**gateway.writers, "labeler": None}}), runner
    ) == ["joint-host:/gateway/labeler: incompatible running release None"]
    assert issues(
        gateway.model_copy(
            update={"writers": {"meiva-root": "compatible", "labeler": "compatible"}}
        ),
        runner,
    ) == ["joint-host:/gateway: missing gateway process proof"]
    assert issues(gateway.model_copy(update={"checkout": "old"}), runner) == [
        "joint-host:/gateway: incompatible applier checkout old"
    ]
    assert issues(
        gateway, runner.model_copy(update={"writers": {**runner.writers, "meiva-root": "old"}})
    ) == ["joint-host:/runner/meiva-root: incompatible running release old"]
    assert issues(gateway, runner) == []


def test_forward_readiness_requires_a_registered_home_for_legacy_machines(
    db_conn: psycopg.Connection,
) -> None:
    _ = db_conn.execute("INSERT INTO machines (name) VALUES ('legacy-host')")
    units = registered_units(db_conn)
    assert forward_issues(units, [], compatible=lambda _sha: True) == [
        "legacy-host: no registered home"
    ]


@pytest.mark.parametrize("report_home", ["registered", "other"])
def test_local_unit_probe_binds_gateway_sha_to_live_home(
    short_tmp: Path, db_url: str, redis_url: str, report_home: str
) -> None:
    resolved_tmp = short_tmp.resolve()
    home = resolved_tmp / "gateway"
    home.mkdir()
    pidfile = home / "run" / "memory_indexer.pid"
    pidfile.parent.mkdir()
    _ = pidfile.write_text("1234")
    sha = "a" * 40
    with (
        serve_json(
            {
                "name": "memory_indexer",
                "pid": 1234,
                "home": str(
                    resolved_tmp / ("gateway" if report_home == "registered" else report_home)
                ),
                "sha": sha,
            }
        ) as indexer,
        serve(home=home) as supervisor,
    ):
        supervisor["root"]["source_sha"] = "b" * 40
        supervisor["units"] = [{"id": "memory-indexer", "state": "running", "attach": "root"}]
        _ = (home / ".env").write_text(
            "MEIVA_MACHINE_NAME=joint-host\n"
            "MEIVA_MACHINE_HOST=127.0.0.1\n"
            "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
            "MEIVA_TIMEZONE=UTC\n"
            f"MEIVA_DB_URL={db_url}\n"
            f"MEIVA_REDIS_URL={redis_url}\n"
            f"MEIVA_MEMORY_INDEXER_HEALTH_PORT={indexer.url.rsplit(':', 1)[1]}\n"
        )
        result = run_host_shell(
            [sys.executable, "-m", "cli.fleet_update.probes.forward_unit"],
            cwd=repo_root(),
            env={
                "HOME": str(short_tmp),
                "MEIVA_HOME": str(home),
                "MEIVA_CONFIG_FETCH": "skip",
                "PATH": os.environ["PATH"],
            },
            timeout=30,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    facts = [
        UnitProof.model_validate_json(line.removeprefix(PROOF_PREFIX))
        for line in result.stdout.splitlines()
        if line.startswith(PROOF_PREFIX)
    ]
    assert len(facts) == 1
    assert facts[0].unit == UnitIdentity(machine="joint-host", home=str(home))
    assert facts[0].writers["meiva-root"] == "b" * 40
    assert facts[0].writers["memory-indexer"] == (sha if report_home == "registered" else None)
