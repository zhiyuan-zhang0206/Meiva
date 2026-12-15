# meiva:note
# `meiva restart` end to end: its probes, readiness gate, stop leg and start leg against a root.
#
# What each leg means for the next (`restart_plan`) and which units a stop touches
# (`reconcile_plan.plan_tree_stop`) are asserted on values. These tests run the whole command:
# the root is a real control socket (`run.root`) whose own record of the verbs it served is
# the evidence of what the restart did, the lifecycle journal is the real file under the process
# home, and the start leg publishes serving only through the suite's Postgres and a local gateway.

from __future__ import annotations

import json
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import pytest

from base.clock import SYSTEM_TIMERS
from base.deploy.lifecycle import status_journal
from base.deploy.lifecycle.home_lifecycle_locks import resource_lock
from base.deploy.lifecycle.status_journal import LifecycleOp
from base.deploy.tests.containers import free_port
from base.host.boundary.json_values import is_object_list
from base.host.db_authority.model import GenerationSecret
from base.host.db_authority.tests.generation import (
    seed_write_generation as seed_write_generation,
)
from base.host.env.bootstrap import snapshot_path
from base.host.exit_codes import RESTART_DECLINED_EXIT_CODE
from base.native_process.os_platform import LockTimeoutError
from base.paths import root_manifests_path, root_run_dir
from cli.commands.lifecycle import root_driver
from cli.commands.lifecycle.stop.restart import LegHook, LegRunner, run_restart
from cli.commands.lifecycle.stop.restart_plan import Leg, RestartRequest
from cli.commands.lifecycle.tests.scripted_root import UnitRow
from cli.commands.lifecycle.tests.startup.start_harness import (
    STATUS_PATH,
    StartRun,
    gateway_listener,
    host_steps,
)
from cli.commands.lifecycle.tests.stop.stop_support import (
    REDIS_ADMIN_AUTH,
    cluster_redis,
    redis_answers,
)

pytestmark = pytest.mark.real_service_readiness_gate

RUNNER = frozenset({"agent-runner"})
GATEWAY = frozenset({"gateway"})
PTY = "pty-sessions"
SELECTION = (PTY, "otel-collector")


# meiva:note
# The verbs the root served, in order, without the read-only `status` polls.
def _served(calls: list[tuple[str, str | None]]) -> list[tuple[str, str | None]]:
    return [call for call in calls if call[0] != "status"]


def _journal(process_home: Path) -> LifecycleOp:
    journal = status_journal.read(process_home)
    assert journal is not None, "the run wrote no journal"
    return journal


# meiva:note
# The `result` object the finished journal records, refused when the run wrote none.
def _result(journal: LifecycleOp) -> dict[str, object]:
    assert journal.result is not None, "the journal records no result"
    return journal.result


def _tree(run: StartRun) -> tuple[list[UnitRow], str]:
    generation = run.generation(RUNNER, run.roster(RUNNER, only=SELECTION))
    return [
        UnitRow(name, manifest_digest=generation.units[name]) for name in SELECTION
    ], generation.launch_digest


@pytest.mark.parametrize("selection", [SELECTION, ("otel-collector",)])
def test_a_restart_keeps_pty_even_when_only_the_other_unit_is_selected(
    start_run: StartRun, capsys: pytest.CaptureFixture[str], selection: tuple[str, ...]
) -> None:
    run = start_run
    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url)
        rows, launch_digest = _tree(run)

        with run.root(rows, launch_digest=launch_digest) as root:
            assert run.restart(only=selection, keep_shell_sessions=True) == 0

    assert _served(root.calls) == [("down", "otel-collector"), ("up", "otel-collector")]
    assert all(row.state == "running" for row in rows)
    assert gateway.requests == [STATUS_PATH] * 3, (
        "the gateway was dialled by the preflight probe before anything stopped, by the start "
        "leg's own probe and by the start leg's status block"
    )
    assert run.serving_published, "the start leg published serving again"
    journal = _journal(run.home)
    assert journal.complete and journal.result == {"rc": 0, "error": None}
    assert [phase.name for phase in journal.phases] == [
        "preflight",
        "preflight",
        "preflight",
        "stop",
        "services",
        "start",
    ]
    out = capsys.readouterr().out
    assert "[meiva restart]" in out and "preflight: probe gateway" in out


# meiva:note
# The restart's start leg waits for readiness within the budget the operator gave it, and its
# result is the restart's: a gate that the root accepts and that exits again at once never
# becomes ready, so the leg fails when its own `start_timeout` runs out, not the start's default
# wait, and the journal says the start leg is what failed. PTY sessions keep this root alive
# across the stop, and the gateway host's own data plane is a real Redis.
def test_the_start_leg_waits_only_as_long_as_the_operators_start_timeout(
    start_run: StartRun,
    tmp_path: Path,
    seed_write_generation: Callable[[Path], GenerationSecret],
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = start_run
    seed_write_generation(run.home)
    run.command.config.set_field("browser_cdp_port", free_port())
    with cluster_redis(tmp_path / "redis", refuse_shutdown=False) as port:
        run.declare(gateway=True, agent_runner=False)
        run.command.config.set_field("redis_url", f"redis://127.0.0.1:{port}")
        run.command.config.set_field("redis_admin_password", REDIS_ADMIN_AUTH)
        _ = (run.home / ".env").write_text(
            "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
            f"MEIVA_DB_URL={run.database_factory.db_url()}\n"
            f"MEIVA_REDIS_URL=redis://127.0.0.1:{port}\n"
        )
        selection = (PTY, "gate")
        generation = run.generation(GATEWAY, run.roster(GATEWAY, only=selection))
        rows = [
            UnitRow("gate", manifest_digest=generation.units["gate"], stays_down=True),
            UnitRow(PTY, manifest_digest=generation.units[PTY]),
        ]
        started = time.monotonic()
        with run.root(rows, launch_digest=generation.launch_digest) as root:
            rc = run.restart(only=selection, keep_shell_sessions=True, start_timeout=0.2)
        elapsed = time.monotonic() - started

    assert rc != 0
    assert elapsed < 30, "the start leg did not wait out the start's own default budget"
    served = _served(root.calls)
    assert served[-1] == ("up", "gate") and set(served[:-1]) == {("down", "gate")}
    journal = _journal(run.home)
    result = _result(journal)
    assert journal.complete and result["rc"] == rc
    assert result["error"] == f"start leg failed with rc={rc}"
    output = result["start_leg_output"]
    assert is_object_list(output), "the journal keeps the words the start leg printed"
    assert any(isinstance(line, str) and "1 service(s) not ready" in line for line in output), (
        "the journal keeps the words the start leg printed"
    )
    assert not run.serving_published
    err = capsys.readouterr().err
    assert "1 service(s) not ready" in err and "meiva-gate" in err
    assert "the 0s readiness bound" in err, "the wait was bounded by the operator's start timeout"


# meiva:note
# A restart runs its start in-process and never execs `.venv/bin/meiva`, so a checkout whose
# launcher is not executable does not stop it: the same checkout would refuse an update's start.
def test_a_launcher_the_restart_never_execs_does_not_refuse_it(
    start_run: StartRun, capsys: pytest.CaptureFixture[str]
) -> None:
    run = start_run
    run.command.config.set_field("browser_cdp_port", free_port())
    launcher = run.runtime.code_root / ".venv" / "bin" / "meiva"
    launcher.write_text("#!/bin/sh\n")
    launcher.chmod(0o644)
    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url)
        rows, launch_digest = _tree(run)

        with run.root(rows, launch_digest=launch_digest) as root:
            assert run.restart(only=SELECTION, keep_shell_sessions=True) == 0

    assert [call for call in _served(root.calls) if call[0] == "up"] == [("up", "otel-collector")]
    assert "launcher" not in capsys.readouterr().err


# meiva:note
# A unit with no persisted setup can neither register nor probe: the restart is declined before
# the stop leg, the live root is never asked to change anything, and the journal says why.
def test_a_restart_that_the_probes_decline_stops_nothing_and_leaves_the_root_alone(
    start_run: StartRun, capsys: pytest.CaptureFixture[str]
) -> None:
    run = start_run
    rows, launch_digest = _tree(run)

    with run.root(rows, launch_digest=launch_digest) as root:
        rc = run.restart(only=("pty-sessions",))

    assert rc != 0
    assert "refusing restart: preflight probes failed" in capsys.readouterr().err
    assert _served(root.calls) == [], "nothing was stopped, and nothing was started"
    assert all(row.state == "running" for row in rows)
    journal = _journal(run.home)
    assert journal.complete and journal.result == {
        "rc": rc,
        "error": "preflight probes failed",
    }


@pytest.mark.parametrize(
    ("change", "diagnosis"),
    [
        ("configuration", "root launch inputs"),
        ("missing unit", "otel-collector"),
        ("unit manifest", "otel-collector"),
    ],
)
def test_a_changed_live_generation_refuses_restart_before_the_stop(
    start_run: StartRun,
    capsys: pytest.CaptureFixture[str],
    change: str,
    diagnosis: str,
) -> None:
    run = start_run
    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url)
        rows, launch_digest = _tree(run)
        if change == "configuration":
            _ = (run.home / ".env").write_text(
                "MEIVA_EMBEDDINGGEMMA_LITERT_PATH=/different/runtime\n"
            )
        elif change == "missing unit":
            _ = rows.pop()
        else:
            rows[1].manifest_digest = "b" * 64

        with run.root(rows, launch_digest=launch_digest) as root:
            rc = run.restart(only=SELECTION, keep_shell_sessions=True)
            assert rc == RESTART_DECLINED_EXIT_CODE

    assert root.calls and _served(root.calls) == []
    assert all(row.state == "running" for row in rows)
    journal = _journal(run.home)
    assert journal.complete and _result(journal) == {
        "rc": RESTART_DECLINED_EXIT_CODE,
        "error": "start admission preflight failed",
    }
    assert [(phase.name, phase.ok) for phase in journal.phases] == [
        ("preflight", True),
        ("preflight", True),
        ("preflight", False),
    ]
    err = capsys.readouterr().err
    assert f"immutable root generation: {diagnosis}" in err
    assert "nothing was stopped" in err
    assert "`meiva stop`" in err and "`meiva start`" in err


def _restart_with_leg_hook(run: StartRun, hook: LegHook) -> int:
    request = RestartRequest(
        only_services=SELECTION,
        disabled_services=(),
        all_services=False,
        keep_shell_sessions=True,
        keep_browser=True,
        restart_extras=False,
        force=False,
        timeout=15.0,
        start_timeout=0.2,
    )
    return run_restart(
        request,
        runtime=run.runtime,
        command=run.command,
        database_factory=run.database_factory,
        producer=run.producer,
        retained_children=run.children,
        converge_steps=host_steps(),
        legs=hook,
    )


def test_launch_inputs_changed_at_stop_are_deferred_until_the_next_restart(
    start_run: StartRun,
) -> None:
    run = start_run
    command = run.command

    def edit_at_stop(leg: Leg, execute: LegRunner) -> int:
        if leg in {Leg.ADMISSION, Leg.STOP, Leg.START}:
            with (
                pytest.raises(LockTimeoutError),
                resource_lock(
                    home=run.home,
                    pid=command.pid,
                    purpose="competing start",
                    now=command.clock.now(),
                    timeout_s=0.01,
                ),
            ):
                pytest.fail("a competing lifecycle operation acquired the restart's lock")
        if leg is Leg.STOP:
            _ = (run.home / ".env").write_text(
                "MEIVA_EMBEDDINGGEMMA_LITERT_PATH=/different/runtime\n"
            )
        return execute(leg)

    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url)
        rows, launch_digest = _tree(run)
        with run.root(rows, launch_digest=launch_digest) as root:
            assert _restart_with_leg_hook(run, edit_at_stop) == 0
            assert run.serving_published
            assert _served(root.calls) == [("down", "otel-collector"), ("up", "otel-collector")]
            assert (
                run.restart(only=SELECTION, keep_shell_sessions=True) == RESTART_DECLINED_EXIT_CODE
            )
            assert _served(root.calls) == [("down", "otel-collector"), ("up", "otel-collector")]
    assert all(row.state == "running" for row in rows)


def _scripted_root_interpreter(run: StartRun, tmp_path: Path) -> Path:
    executable = tmp_path / "scripted-root"
    identity = run.runtime.loaded.model_dump_json()
    _ = executable.write_text(
        f"""#!{sys.executable}
import signal
import sys
from pathlib import Path
from threading import Event

from base.host.runtime_interpreter import LoadedRuntimeIdentity
from base.paths import root_run_dir
from cli.commands.lifecycle.tests.scripted_root import UnitRow, scripted_root
from services.supervision.meiva_root.manifest import load_manifests

home = Path({str(run.home)!r})
registry = load_manifests(Path(sys.argv[sys.argv.index("--manifests") + 1]))
identity = LoadedRuntimeIdentity.model_validate_json({identity!r})
shutdown = Event()
signal.signal(signal.SIGTERM, lambda *_: shutdown.set())
rows = [UnitRow(unit.id, manifest_digest=unit.digest()) for unit in registry.units]
with scripted_root(home, rows, launch_digest=registry.launch_digest, runtime=identity):
    print("ready", flush=True)
    shutdown.wait(60)
(root_run_dir(home) / "meiva-root.sock").unlink(missing_ok=True)
"""
    )
    executable.chmod(0o755)
    return executable


def test_restart_never_sends_down_to_a_replacement_at_the_same_socket(
    start_run: StartRun, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = start_run
    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url)
        rows, digest = _tree(run)
        manifest_path = root_manifests_path(run.home)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        _ = manifest_path.write_text(
            json.dumps(run.manifest(RUNNER, run.roster(RUNNER, only=SELECTION)))
        )
        executable = _scripted_root_interpreter(run, tmp_path)
        children: list[subprocess.Popen[bytes]] = []

        def replace_at_stop(leg: Leg, execute: LegRunner) -> int:
            if leg is Leg.STOP:
                socket_path = root_run_dir(run.home) / "meiva-root.sock"
                _ = socket_path.rename(socket_path.with_name("admitted.sock"))
                child = subprocess.Popen(
                    [str(executable), "--manifests", str(manifest_path)], stdout=subprocess.PIPE
                )
                children.append(child)
                assert child.stdout is not None and child.stdout.readline() == b"ready\n"
            return execute(leg)

        with run.root(rows, launch_digest=digest) as original:
            try:
                assert _restart_with_leg_hook(run, replace_at_stop) != 0
                assert _served(original.calls) == []
                client = root_driver.root_client(run.home, environ={}, pid=run.command.pid)
                snapshot = root_driver.root_status(client)
                assert snapshot is not None and snapshot["root"]["pid"] == children[0].pid
                assert all(row["state"] == "running" for row in snapshot["units"])
            finally:
                for child in children:
                    child.terminate()
                    _ = child.wait(timeout=5.0)
    assert "the connected root is not the admitted native process" in capsys.readouterr().err


def test_a_narrow_restart_cannot_drop_the_live_gateway(
    start_run: StartRun, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = start_run
    run.command.config.set_field("browser_cdp_port", free_port())
    with cluster_redis(tmp_path / "redis", refuse_shutdown=False) as port:
        run.declare(gateway=True, agent_runner=False, remote_plane=True)
        run.command.config.set_field("redis_url", f"redis://127.0.0.1:{port}")
        run.command.config.set_field("redis_admin_password", REDIS_ADMIN_AUTH)
        (run.home / "lgtm-host").touch()
        selection = (PTY, "gate", "otel-collector")
        generation = run.generation(GATEWAY, run.roster(GATEWAY, only=selection))
        rows = [UnitRow(name, manifest_digest=generation.units[name]) for name in selection]

        with run.root(rows, launch_digest=generation.launch_digest) as root:
            rc = run.restart(only=("otel-collector",), keep_shell_sessions=True)

    assert rc == RESTART_DECLINED_EXIT_CODE
    assert root.calls and _served(root.calls) == []
    assert all(row.state == "running" for row in rows)
    assert all(phase.name == "preflight" for phase in _journal(run.home).phases)
    err = capsys.readouterr().err
    assert "would stop units it will not bring back: gate" in err
    assert "`meiva stop` followed by `meiva start`" in err


@pytest.mark.parametrize("valid", [True, False])
def test_restart_loads_the_gateways_disk_configuration_before_stop(
    start_run: StartRun, capsys: pytest.CaptureFixture[str], valid: bool
) -> None:
    run = start_run
    run.declare(gateway=True, agent_runner=False, remote_plane=True)
    gateway_port = free_port()
    run.command.config.set_field("gateway_port", gateway_port)
    port = str(gateway_port) if valid else "not-a-port"
    selection = (PTY, "frontend")
    generation = run.generation(GATEWAY, run.roster(GATEWAY, only=selection))
    rows = [UnitRow(name, manifest_digest=generation.units[name]) for name in selection]
    _ = (run.home / ".env").write_text(
        "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
        "MEIVA_TIMEZONE=UTC\n"
        "MEIVA_DB_URL=postgresql://fixture:fixture@db.invalid:5432/meiva\n"
        "MEIVA_REDIS_URL=rediss://cache.invalid:6380/0\n"
        f"MEIVA_GATEWAY_PORT={port}\n"
    )
    with run.root(rows, launch_digest=generation.launch_digest) as root:
        assert run.restart(only=selection, keep_shell_sessions=True) == RESTART_DECLINED_EXIT_CODE
    assert root.calls and _served(root.calls) == []
    assert all(phase.name == "preflight" for phase in _journal(run.home).phases)
    err = capsys.readouterr().err
    expected = (
        "immutable root generation: root launch inputs"
        if valid
        else "gateway boot configuration validation failed"
    )
    assert expected in err


def test_restart_rejects_disk_role_change_without_bootstrap_delivery(
    start_run: StartRun, capsys: pytest.CaptureFixture[str]
) -> None:
    run = start_run
    with gateway_listener() as gateway:
        run.declare(gateway=True, agent_runner=False, gateway_url=gateway.url, remote_plane=True)
        run.command.config.set_field("gateway_port", free_port())
        selection = (PTY, "gate")
        generation = run.generation(GATEWAY, run.roster(GATEWAY, only=selection))
        rows = [UnitRow(name, manifest_digest=generation.units[name]) for name in selection]

        def edit_after_start_inputs_are_read() -> None:
            _ = (run.home / ".env").write_text(
                "MEIVA_MACHINE_SERVE_GATEWAY=false\n"
                "MEIVA_MACHINE_SERVE_AGENT_RUNNER=true\n"
                f"MEIVA_GATEWAY_URL={gateway.url}\n"
            )

        with run.root(rows, launch_digest=generation.launch_digest) as root:
            root.before_status = edit_after_start_inputs_are_read
            rc = run.restart(only=selection, keep_shell_sessions=True)

    assert rc == RESTART_DECLINED_EXIT_CODE
    assert root.calls and _served(root.calls) == []
    assert gateway.requests == []
    assert not snapshot_path(run.home).exists()
    assert "machine roles changed during restart admission" in capsys.readouterr().err
    assert all(phase.name == "preflight" for phase in _journal(run.home).phases)


def test_restart_can_replace_the_root_and_apply_changed_configuration(
    start_run: StartRun, tmp_path: Path
) -> None:
    run = replace(start_run, command=replace(start_run.command, timers=SYSTEM_TIMERS))
    run.command.config.set_field("browser_cdp_port", free_port())
    with gateway_listener() as gateway:
        run.declare(gateway=False, agent_runner=True, gateway_url=gateway.url, remote_plane=True)
        manifest_path = root_manifests_path(run.home)
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        roster = run.roster(RUNNER, only=SELECTION)
        old_manifest = run.manifest(RUNNER, roster)
        _ = manifest_path.write_text(json.dumps(old_manifest))
        executable = _scripted_root_interpreter(run, tmp_path)
        run = replace(run, runtime=replace(run.runtime, interpreter=executable))

        with subprocess.Popen(
            [str(executable), "--manifests", str(manifest_path)], stdout=subprocess.PIPE
        ) as old_root:
            try:
                assert old_root.stdout is not None and old_root.stdout.readline() == b"ready\n"
                _ = (run.home / ".env").write_text(
                    "MEIVA_EMBEDDINGGEMMA_LITERT_PATH=/different/runtime\n"
                )
                expected = run.generation(RUNNER, roster)
                assert expected.launch_digest != old_manifest["launch_digest"]

                assert run.restart(only=SELECTION, keep_browser=False) == 0
                assert old_root.wait(timeout=5.0) == 0
                assert run.serving_published
                client = root_driver.root_client(run.home, environ={}, pid=run.command.pid)
                snapshot = root_driver.root_status(client)
                assert snapshot is not None
                assert snapshot["root"]["pid"] != old_root.pid
                assert snapshot["root"]["launch_digest"] == expected.launch_digest
            finally:
                for process in [old_root, *run.children]:
                    if process.poll() is None:
                        process.terminate()
                        _ = process.wait(timeout=5.0)


# meiva:note
# A restart keeps the private data plane: its start leg needs the database. The cluster's own
# Redis here is a real instance that a stray `shutdown` would end.
def test_a_restart_on_a_gateway_host_leaves_its_data_plane_running(
    redis_access: None,
    start_run: StartRun,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    run = start_run
    run.command.config.set_field("browser_cdp_port", free_port())
    with cluster_redis(tmp_path / "redis", refuse_shutdown=False) as port:
        run.declare(gateway=True, agent_runner=False)
        run.command.config.set_field("redis_url", f"redis://127.0.0.1:{port}")
        run.command.config.set_field("redis_admin_password", REDIS_ADMIN_AUTH)
        (run.home / "lgtm-host").touch()
        selection = SELECTION
        generation = run.generation(GATEWAY, run.roster(GATEWAY, only=selection))
        rows = [UnitRow(name, manifest_digest=generation.units[name]) for name in selection]

        with run.root(rows, launch_digest=generation.launch_digest) as root:
            assert run.restart(only=selection, keep_shell_sessions=True) == 0

        assert redis_answers(port), "the restart did not stop the cluster's own redis"
    assert _served(root.calls) == [("down", "otel-collector"), ("up", "otel-collector")]
    assert "stopping per-cluster data plane" not in capsys.readouterr().out
