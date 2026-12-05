from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NamedTuple, TypedDict, cast
from urllib.parse import urlsplit, urlunsplit

import pytest

from base.db import connect_url
from base.host.db_authority.unit import GenerationRef, UnitApi, UnitCapability, UnitIdentity
from base.host.env.boot_policy import (
    MIRROR_HOST_PARAM,
    BootstrapFetch,
    MirrorRejectedError,
    issue_config_mirror,
)
from base.host.env.bootstrap import read_config_mirror, resolve_bootstrap_config
from base.host.env.config_lite_table import BUILTIN_CLUSTER_CONFIG_FIELDS
from base.host.env.registry import PLUGIN_CLUSTER_CONFIG_ENV
from base.host.net.tests.local_http import closed_port_url, serve_asgi, serve_json
from base.host.private_storage import write_private_bytes
from base.native_process.code_version import first_parent_count
from base.native_process.root_control.tests.status_root import serve
from base.paths import repo_root
from cli.fleet_update.plan.host_failures import PARTIAL_FAILURE_EXIT
from cli.fleet_update.probes.config import authorize_mirror, fetch_mirror
from cli.fleet_update.probes.receipt import (
    DomainReceipt,
    receipt_from_output,
    require_process_proof,
)
from cli.tests.fleet_update.fleet_update_cluster import Cluster, git, run_host_shell


# meiva:note
# The verification answers for every host, whatever the others did: one machine's failed check
# must not delete what the window learned about the rest, so the run still verifies them and still
# reports a line per host.
def test_one_failed_refresh_still_verifies_and_reports_every_host(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.fail[("refresh", "mac")] = 1
    assert run("up") == PARTIAL_FAILURE_EXIT
    out = capsys.readouterr().out
    matrix = [line.partition("matrix: ")[2] for line in out.splitlines() if "matrix: " in line]
    assert [row.split()[0] for row in matrix] == ["gw", "mac", "lin"]
    assert matrix[0].endswith("serving") and matrix[2].endswith("serving")
    assert matrix[1].startswith("mac failed at 'packages refresh'")
    assert "plugins verify" in out and "schedules verify" in out


def test_a_host_that_never_started_is_reported_skipped_not_missing(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.fail[("start", "lin")] = 1
    assert run("up") == PARTIAL_FAILURE_EXIT
    out = capsys.readouterr().out
    matrix = [line.partition("matrix: ")[2] for line in out.splitlines() if "matrix: " in line]
    assert len(matrix) == 3
    assert matrix[0] == "gw serving" and matrix[1] == "mac serving"
    assert matrix[2].startswith("lin failed at 'start'")


def test_a_dry_run_says_the_helper_gate_was_not_evaluated(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    _, run = env
    assert run("run", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "helper gate: NOT evaluated" in out
    assert out.count("matrix: ") == 3 and "skipped: dry run" in out


@pytest.mark.parametrize("fault", ["valid", "generation", "host", "expired", "short", "legacy"])
def test_prestage_requests_and_atomically_publishes_only_authorized_mirrors(
    tmp_path: Path, fault: str
) -> None:
    host = "runner.example"
    bearer = "fixture-bearer"
    now = 1_000_000
    values = {
        "MEIVA_DB_URL": "postgresql://gateway/db",
        PLUGIN_CLUSTER_CONFIG_ENV: json.dumps(
            {
                plugin: dict.fromkeys(fields)
                for plugin, fields in BUILTIN_CLUSTER_CONFIG_FIELDS.items()
            }
        ),
    }
    envelope = issue_config_mirror(
        values, bearer=bearer, machine_host="other.example" if fault == "host" else host, now=now
    )
    if fault == "generation":
        envelope["generation"] = "0" * 64
    if fault in ("expired", "short"):
        now = envelope["expires_at"] - (1 if fault == "short" else 0)
    with serve_json(values if fault == "legacy" else envelope) as server:
        env = {
            "MEIVA_GATEWAY_URL": server.url,
            "MEIVA_MACHINE_HOST": host,
            "MEIVA_API_TOKEN": bearer,
        }

        def stage() -> None:
            _ = authorize_mirror(
                env,
                home=tmp_path,
                stage=True,
                now=lambda: now,
                minimum_lifetime=60,
                fetch=fetch_mirror,
            )

        if fault == "valid":
            stage()
            installed = read_config_mirror(home=tmp_path, bearer=bearer, machine_host=host, now=now)
            assert installed == envelope
        else:
            with pytest.raises(MirrorRejectedError):
                stage()
            assert not (tmp_path / "bootstrap-mirror-enrolled").exists()
            assert not (tmp_path / "run" / "bootstrap-mirror.json").exists()
    assert len(server.requests) == 1
    assert server.requests[0].path == f"/api/bootstrap?{MIRROR_HOST_PARAM}={host}"
    assert server.requests[0].headers["authorization"] == f"Bearer {bearer}"


def _domain_line(target: str, *, config: str, applied: str, components: dict[str, str]) -> str:
    checks = {"checkpoint": "ready", **components}
    return DomainReceipt(target, "runner", config, "e" * 64, applied, checks).line()


def test_down_waits_for_every_target_receipt_before_first_stop(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env

    assert run("down") == 0

    scripts = [script for _, script in cluster.commands]
    staged = [i for i, script in enumerate(scripts) if "probes prepare" in script]
    destructive = [i for i, script in enumerate(scripts) if 'meiva" stop' in script]
    assert len(staged) == len(destructive) == 3
    assert max(staged) < min(destructive)
    assert all(cluster.new in scripts[i] for i in staged)


@pytest.mark.parametrize(
    ("fault", "detail"),
    [
        ("expired", "expired mirror"),
        ("legacy", "domain receipt version"),
        ("floor-missing", "omitted database minimum evidence"),
        ("floor", "target version 10 below minimum 11"),
        ("checkpoint", "checkpoint schema is not current"),
        ("config", "runner config generation"),
        ("schema", "schema version"),
        ("harness", "harness/codex"),
    ],
)
def test_invalid_compatibility_evidence_refuses_the_entire_stop_wave(
    env: tuple[Cluster, Callable[..., int]],
    capsys: pytest.CaptureFixture[str],
    fault: str,
    detail: str,
) -> None:
    cluster, run = env
    floor = {"code-floor": "target version 10 below minimum 11" if fault == "floor" else "ready"}
    receipt = _domain_line(
        cluster.new,
        config=("b" if fault == "config" else "c") * 64,
        applied=("a" if fault == "schema" else "e") * 64,
        components={
            "config": "ready",
            "schema": "migration-pending" if fault == "schema" else "ready",
            "checkpoint": "checkpoint schema is not current" if fault == "checkpoint" else "ready",
            "harness/codex": "version is incompatible" if fault == "harness" else "ready",
            **({} if fault == "floor-missing" else floor),
        },
    )
    cluster.probe_replies[("prepare", "lin")] = {
        "expired": (1, "domain config: expired mirror"),
        "legacy": (0, receipt.replace('"version": 2', '"version": 1')),
    }.get(fault, (0, receipt))

    assert run("run") == 2

    assert not {"stop", "silence-open", "switch"} & {kind for kind, _ in cluster.effects}
    assert detail in capsys.readouterr().out
    assert all(host["head"] == cluster.old for host in cluster.hosts.values())


def test_live_process_proof_does_not_hide_schedule_readiness_failure(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    cluster.probe_replies[("ready", "lin")] = (
        0,
        _domain_line(
            cluster.new,
            config="c" * 64,
            applied="e" * 64,
            components={"config": "ready", "schema": "ready", "schedule-manager": "down"},
        ),
    )
    cluster.probe_replies[("supervision", "mac")] = (1, "meiva-root: missing unit pty-sessions")

    assert run("run") == PARTIAL_FAILURE_EXIT

    output = capsys.readouterr().out
    assert f"lin| FLEET_SUPERVISION={cluster.new}" in output
    assert "lin failed at 'domain readiness': schedule-manager: down" in output
    assert "mac failed at 'process supervision'" in output
    assert f"config {'c' * 64}" in output
    assert f"schema {'e' * 64}" in output


def test_up_only_reports_an_explicit_legacy_degradation(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    for phase in ("supervision", "ready"):
        cluster.probe_replies[(phase, "mac")] = (0, "FLEET_PROBE_UNSUPPORTED")

    assert run("up") == 0

    output = capsys.readouterr().out
    assert "mac: process supervision unavailable on this legacy checkout" in output
    assert "mac: domain readiness unavailable on this legacy checkout" in output


def _probe_home(tmp_path: Path, db_url: str, redis_url: str) -> Path:
    home = tmp_path / ".meiva"
    home.mkdir()
    redis = urlsplit(redis_url)
    remote_redis = urlunsplit(redis._replace(netloc=f"redis.fixture:{redis.port}"))
    _ = (home / ".env").write_text(
        "MEIVA_MACHINE_NAME=fixture-gateway\n"
        "MEIVA_MACHINE_HOST=127.0.0.1\n"
        "MEIVA_MACHINE_SERVE_GATEWAY=true\n"
        f"MEIVA_DB_URL={db_url}\n"
        f"MEIVA_REDIS_URL={remote_redis}\n"
    )
    return home


def _target_probe(
    home: Path, phase: str, target: str, *selection: str
) -> subprocess.CompletedProcess[str]:
    return run_host_shell(
        [sys.executable, "-m", "cli.fleet_update.probes", phase, target, *selection],
        cwd=repo_root(),
        env=_probe_env(home),
        timeout=30,
    )


def _probe_env(home: Path) -> dict[str, str]:
    return {
        "HOME": str(home.parent),
        "PATH": os.environ["PATH"],
        "MEIVA_HOME": str(home),
        "MEIVA_CONFIG_FETCH": "skip",
    }


def test_target_probe_reads_real_applied_schema_and_persists_only_receipt_metadata(
    tmp_path: Path, db_url: str, redis_url: str
) -> None:
    home = _probe_home(tmp_path, db_url, redis_url)
    target = git(repo_root(), "rev-parse", "HEAD")
    result = _target_probe(home, "prepare", target, "--all-services")

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = receipt_from_output(result.stdout, target=target)
    assert receipt.applied == receipt.schema
    assert receipt.components["schema"] == "ready"
    assert receipt.components["code-floor"] == "ready"
    assert receipt.components["schedule-manager"] == "selected"
    path = home / "updates" / "fleet-domain-receipt.json"
    assert path.stat().st_mode & 0o777 == 0o600
    assert receipt.components["checkpoint"] == "ready"
    assert path.read_text() == receipt.encode()
    assert db_url not in result.stdout and db_url not in path.read_text()


@pytest.mark.parametrize("phase", ["prepare", "stop-guard"])
def test_prepare_and_stop_guard_refuse_a_target_below_the_live_db_floor(
    tmp_path: Path, db_url: str, redis_url: str, phase: str
) -> None:
    home = _probe_home(tmp_path, db_url, redis_url)
    target = git(repo_root(), "rev-parse", "HEAD")
    version = first_parent_count(repo_root(), target)
    floor = version + 1
    with connect_url(db_url) as conn:
        _ = conn.execute("UPDATE deployment_state SET min_code_version = %s WHERE id = 1", (floor,))
    try:
        result = _target_probe(home, phase, target, "--all-services")
    finally:
        with connect_url(db_url) as conn:
            _ = conn.execute("UPDATE deployment_state SET min_code_version = 0 WHERE id = 1")

    assert result.returncode == 1, result.stdout + result.stderr
    assert f"target version {version}" in result.stdout
    assert f"database minimum {floor}" in result.stdout
    assert not (home / "updates" / "fleet-domain-receipt.json").exists()
    assert not (home / "updates" / "fleet-supervision-expectation.json").exists()


@pytest.mark.parametrize("phase", ["prepare", "ready"])
def test_target_probe_rejects_a_gap_in_real_checkpoint_migrations(
    tmp_path: Path, db_url: str, redis_url: str, phase: str
) -> None:
    home = _probe_home(tmp_path, db_url, redis_url)
    target = git(repo_root(), "rev-parse", "HEAD")
    with connect_url(db_url) as conn:
        deleted = conn.execute("DELETE FROM checkpoint_migrations WHERE v = 0").rowcount
    assert deleted == 1
    try:
        result = _target_probe(home, phase, target, "--only-service", "schedule-manager")
    finally:
        with connect_url(db_url) as conn:
            _ = conn.execute("INSERT INTO checkpoint_migrations (v) VALUES (0)")

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = receipt_from_output(result.stdout, target=target)
    assert receipt.components["schema"] == "ready"
    assert "missing=[0]" in receipt.components["checkpoint"]


@pytest.mark.parametrize("version", ["target", "stale", "missing"])
def test_target_readiness_requires_the_full_sha_from_the_live_service(
    tmp_path: Path, db_url: str, redis_url: str, version: str
) -> None:
    home = _probe_home(tmp_path, db_url, redis_url)
    target = git(repo_root(), "rev-parse", "HEAD")
    stale = target[:7] + ("a" if target[7] != "a" else "b") + target[8:]
    sha = {"target": target, "stale": stale, "missing": None}[version]
    pidfile = home / "run" / "schedule_manager.pid"
    pidfile.parent.mkdir()
    _ = pidfile.write_text("1234")
    with serve_json(
        {"name": "schedule_manager", "home": str(home), "pid": 1234, "sha": sha}
    ) as server:
        with (home / ".env").open("a") as env_file:
            _ = env_file.write(
                f"MEIVA_SCHEDULE_MANAGER_HEALTH_PORT={server.url.rsplit(':', 1)[1]}\n"
            )
        result = _target_probe(home, "ready", target, "--only-service", "schedule-manager")

    assert result.returncode == 0, result.stdout + result.stderr
    receipt = receipt_from_output(result.stdout, target=target)
    state = receipt.components["schedule-manager"]
    if version == "target":
        assert state == "ready"
    else:
        assert state == f"running SHA {sha or 'unavailable'} differs from target {target}"


def _runner_probe_home(home: Path, db_url: str, gateway_url: str, bearer: str) -> None:
    parsed = urlsplit(db_url)
    endpoint = urlunsplit(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]))
    assert parsed.username is not None
    capability = UnitCapability(
        version=1,
        unit=UnitIdentity(machine="lin", home=str(home)),
        endpoint=endpoint,
        generation=GenerationRef(number=1, credential_digest="a" * 64),
        role=parsed.username,
        password=parsed.password or "fixture-password-meiva-fleet-probe",
        bundle="0" * 32,
        api=UnitApi(token=bearer, gateway="b" * 64, telemetry="c" * 40),
    )
    home.mkdir()
    _ = (home / ".env").write_text(
        "MEIVA_MACHINE_NAME=lin\n"
        "MEIVA_MACHINE_HOST=lin.fixture\n"
        "MEIVA_MACHINE_SERVE_GATEWAY=false\n"
        "MEIVA_MACHINE_SERVE_AGENT_RUNNER=true\n"
        f"MEIVA_GATEWAY_URL={gateway_url}\n"
    )
    authority = home / "db-authority" / "unit.json"
    authority.parent.mkdir()
    write_private_bytes(authority, capability.model_dump_json().encode())


class _ExpectedLaunch(TypedDict):
    launch_digest: str
    selection: list[str]
    target: str
    units: dict[str, str]


def _expected_launch(path: Path) -> _ExpectedLaunch:
    return cast(_ExpectedLaunch, json.loads(path.read_text()))


def _stage_runner_launch(
    home: Path, target: str, selection: tuple[str, ...], bearer: str
) -> _ExpectedLaunch:
    stage_path = home / "updates" / "fleet-supervision-expectation.json"
    staged = _target_probe(home, "prepare", target, *selection)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    worktree_launch = _expected_launch(stage_path)

    launch_repo = home / "source"
    launch_repo.mkdir()
    staged = _target_probe(home, "prepare", target, "--launch-repo", str(launch_repo), *selection)
    assert staged.returncode == 0, staged.stdout + staged.stderr
    assert stage_path.stat().st_mode & 0o777 == 0o600
    assert bearer not in stage_path.read_text()
    expected = _expected_launch(stage_path)
    assert expected["target"] == target and expected["selection"] == list(selection)
    assert set(expected["units"]) == {"schedule-manager"}
    assert expected["units"] != worktree_launch["units"]
    return expected


def _runner_bootstrap_values(db_url: str, redis_url: str) -> dict[str, str]:
    parsed = urlsplit(db_url)
    endpoint = urlunsplit(parsed._replace(netloc=parsed.netloc.rsplit("@", 1)[-1]))
    return {
        "MEIVA_DB_URL": endpoint,
        "MEIVA_REDIS_URL": redis_url,
        PLUGIN_CLUSTER_CONFIG_ENV: json.dumps(
            {
                plugin: dict.fromkeys(fields)
                for plugin, fields in BUILTIN_CLUSTER_CONFIG_FIELDS.items()
            }
        ),
    }


def test_expired_mirror_preserves_the_authenticated_supervision_proof(
    db_url: str, redis_url: str, tmp_path: Path
) -> None:
    target = git(repo_root(), "rev-parse", "HEAD")
    selection = ("--only-service", "schedule-manager")
    bearer = "fixture-bearer-meiva-fleet-supervision"
    values = _runner_bootstrap_values(db_url, redis_url)
    instant = tmp_path.stat().st_mtime
    fresh = issue_config_mirror(values, bearer=bearer, machine_host="lin.fixture", now=instant)
    expired = issue_config_mirror(
        values, bearer=bearer, machine_host="lin.fixture", now=instant - 90_000
    )
    assert fresh["generation"] == expired["generation"]
    with TemporaryDirectory(prefix="fleet-ipc-") as scratch, serve_json(fresh) as gateway:
        home = Path(scratch).resolve() / ".meiva"
        _runner_probe_home(home, db_url, gateway.url, bearer)
        expected = _stage_runner_launch(home, target, selection, bearer)

        with serve(home=home) as answer:
            answer["root"]["launch_digest"] = expected["launch_digest"]
            answer["units"] = [
                {"id": name, "state": "running", "manifest_digest": digest}
                for name, digest in expected["units"].items()
            ]
            fresh_proof = _target_probe(
                home, "supervision", target, "--require-preflight", *selection
            )
            assert fresh_proof.returncode == 0, (fresh_proof.stdout, fresh_proof.stderr)
            require_process_proof(fresh_proof.stdout, target=target)

            _ = (home / "run" / "bootstrap-mirror.json").write_text(json.dumps(expired))
            proof = _target_probe(home, "supervision", target, "--require-preflight", *selection)
            domain = _target_probe(home, "ready", target, "--require-preflight", *selection)

            wrong_selection = _target_probe(
                home, "supervision", target, "--require-preflight", "--all-services"
            )
            assert wrong_selection.returncode == 1
            assert "no staged launch expectation" in wrong_selection.stdout

            answer["root"]["launch_digest"] = "0" * 64
            changed = _target_probe(home, "supervision", target, "--require-preflight", *selection)
            assert changed.returncode == 1
            assert "differs from expected" in changed.stdout

    assert proof.returncode == 0, (proof.stdout, proof.stderr)
    require_process_proof(proof.stdout, target=target)
    assert domain.returncode == 1 and "expired mirror" in domain.stdout


def test_pending_schema_migration_recovers_stopped_runners_when_one_stop_fails(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    for alias in cluster.hosts:
        receipt = DomainReceipt(
            cluster.new,
            "local" if alias == "gw" else "runner",
            "c" * 64,
            "e" * 64,
            "d" * 64,
            {
                "config": "ready",
                "schema": "migration-pending",
                "checkpoint": "ready",
                "code-floor": "ready",
            },
        )
        cluster.probe_replies[("prepare", alias)] = (0, receipt.line())
    cluster.stop_fails["lin"] = 1
    cluster.stop_fails_leaves_up.add("lin")

    assert run("run") == 1

    assert ("stop", "gw") not in cluster.effects
    assert ("oneshot", "mac") in cluster.effects
    assert all(host["up"] and host["head"] == cluster.old for host in cluster.hosts.values())
    assert "schema-changing rollout stopped before gateway" in capsys.readouterr().out


def _command_indices(commands: list[tuple[str, str]], alias: str, needle: str) -> list[int]:
    return [i for i, (host, cmd) in enumerate(commands) if host == alias and needle in cmd]


def test_up_refreshes_runner_mirrors_after_gateway_bootstrap(
    env: tuple[Cluster, Callable[..., int]],
) -> None:
    cluster, run = env
    assert run("run") == 0
    gw_boot = _command_indices(cluster.commands, "gw", " - bootstrap")[0]
    for runner, start_marker in (("mac", "launchctl bootstrap"), ("lin", 'meiva" start')):
        refreshed = _command_indices(cluster.commands, runner, "probes refresh-mirror")
        started = _command_indices(cluster.commands, runner, start_marker)
        assert len(refreshed) == 1 and len(started) == 1 and gw_boot < refreshed[0] < started[0]
    assert not _command_indices(cluster.commands, "gw", "probes refresh-mirror")


def test_up_isolates_runner_mirror_refresh_failure_and_legacy_checkout(
    env: tuple[Cluster, Callable[..., int]], capsys: pytest.CaptureFixture[str]
) -> None:
    cluster, run = env
    assert run("down") == 0
    cluster.probe_replies[("refresh-mirror", "lin")] = (
        1,
        "domain config: invalid mirror (rejected)",
    )
    assert run("up") == PARTIAL_FAILURE_EXIT
    out = capsys.readouterr().out
    assert "matrix: gw serving" in out and "matrix: mac serving" in out
    assert "matrix: lin failed at 'mirror refresh'" in out
    assert ("start", "lin") not in cluster.effects[cluster.run_started_at :]

    assert run("down") == 0
    cluster.probe_replies[("refresh-mirror", "lin")] = (0, "FLEET_PROBE_UNSUPPORTED")
    assert run("up") == 0
    assert "lin: mirror refresh unavailable on this legacy checkout" in capsys.readouterr().out


def _rotated_envelopes(
    db_url: str, redis_url: str, *, bearer: str, instant: float
) -> tuple[dict[str, object], dict[str, object]]:
    old_values = _runner_bootstrap_values(db_url, redis_url)
    new_values = {**old_values, "LIQUID_API_KEY": "liquid-key-after-gateway-rollout"}
    old_env = issue_config_mirror(
        old_values, bearer=bearer, machine_host="lin.fixture", now=instant
    )
    new_env = issue_config_mirror(
        new_values, bearer=bearer, machine_host="lin.fixture", now=instant + 1
    )
    assert old_env["generation"] != new_env["generation"]
    return cast(dict[str, object], old_env), cast(dict[str, object], new_env)


class _RotatingRunner(NamedTuple):
    home: Path
    launch_repo: Path
    gateway_url: str
    target: str
    instant: float
    old_env: dict[str, object]
    new_env: dict[str, object]
    served: list[dict[str, object]]


@contextmanager
def _rotating_runner(
    db_url: str, redis_url: str, *, bearer: str, tmp_path: Path
) -> Generator[_RotatingRunner]:
    from starlette.applications import Starlette
    from starlette.requests import Request
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    instant = tmp_path.stat().st_mtime
    old_env, new_env = _rotated_envelopes(db_url, redis_url, bearer=bearer, instant=instant)
    served = [old_env]

    async def bootstrap_route(_request: Request) -> JSONResponse:
        return JSONResponse(served[0])

    app = Starlette(routes=[Route("/api/bootstrap", bootstrap_route)])
    with TemporaryDirectory(prefix="fleet-mirror-") as scratch, serve_asgi(app) as gateway_url:
        home = Path(scratch).resolve() / ".meiva"
        _runner_probe_home(home, db_url, gateway_url, bearer)
        launch_repo = home / "source"
        launch_repo.mkdir()
        yield _RotatingRunner(
            home,
            launch_repo,
            gateway_url,
            git(repo_root(), "rev-parse", "HEAD"),
            instant,
            old_env,
            new_env,
            served,
        )


def _run_supervision(
    home: Path, target: str, expected: _ExpectedLaunch, *selection: str
) -> subprocess.CompletedProcess[str]:
    with serve(home=home) as answer:
        answer["root"]["launch_digest"] = expected["launch_digest"]
        answer["units"] = [
            {"id": name, "state": "running", "manifest_digest": digest}
            for name, digest in expected["units"].items()
        ]
        return _target_probe(home, "supervision", target, "--require-preflight", *selection)


def _refresh_probe(
    home: Path, target: str, launch_repo: Path, *selection: str
) -> subprocess.CompletedProcess[str]:
    return _target_probe(
        home,
        "refresh-mirror",
        target,
        "--start-budget",
        "60",
        "--launch-repo",
        str(launch_repo),
        *selection,
    )


def test_refresh_mirror_adopts_new_gateway_generation_within_freshness_window(
    db_url: str, redis_url: str, tmp_path: Path
) -> None:
    selection = ("--only-service", "schedule-manager")
    bearer = "fixture-bearer-meiva-fleet-mirror-rotate"
    with _rotating_runner(db_url, redis_url, bearer=bearer, tmp_path=tmp_path) as ctx:
        home, target = ctx.home, ctx.target
        (home / "run").mkdir(parents=True)
        _ = (home / "run" / "schedule_manager.pid").write_text("1234")
        with serve_json(
            {"name": "schedule_manager", "home": str(home), "pid": 1234, "sha": target}
        ) as health:
            with (home / ".env").open("a") as env_file:
                _ = env_file.write(
                    f"MEIVA_SCHEDULE_MANAGER_HEALTH_PORT={health.url.rsplit(':', 1)[1]}\n"
                )
            prepared = _target_probe(
                home, "prepare", target, "--launch-repo", str(ctx.launch_repo), *selection
            )
            assert prepared.returncode == 0, prepared.stdout + prepared.stderr
            expectation_path = home / "updates" / "fleet-supervision-expectation.json"
            before = _expected_launch(expectation_path)

            ctx.served[0] = ctx.new_env
            boot_env = {
                "MEIVA_GATEWAY_URL": ctx.gateway_url,
                "MEIVA_MACHINE_HOST": "lin.fixture",
                "MEIVA_API_TOKEN": bearer,
            }
            stale = resolve_bootstrap_config(
                boot_env, home=home, now=ctx.instant + 120, tuning=BootstrapFetch(attempts=1)
            )
            assert (
                stale.source == "authorized_mirror"
                and stale.generation == ctx.old_env["generation"]
            )
            drifted = _target_probe(home, "ready", target, "--require-preflight", *selection)
            assert drifted.returncode == 1 and "differs from installed generation" in drifted.stdout

            refreshed = _refresh_probe(home, target, ctx.launch_repo, *selection)
            assert refreshed.returncode == 0 and "refreshed config" in refreshed.stdout
            after = _expected_launch(expectation_path)
            assert after["target"] == target and after["selection"] == list(selection)
            assert after["launch_digest"] == before["launch_digest"]

            fresh = resolve_bootstrap_config(
                boot_env, home=home, now=ctx.instant + 120, tuning=BootstrapFetch(attempts=1)
            )
            assert (
                fresh.source == "authorized_mirror"
                and fresh.generation == ctx.new_env["generation"]
            )
            assert fresh.values["LIQUID_API_KEY"] == "liquid-key-after-gateway-rollout"

            proof = _run_supervision(home, target, after, *selection)
            assert proof.returncode == 0, (proof.stdout, proof.stderr)
            require_process_proof(proof.stdout, target=target)

            ready = _target_probe(home, "ready", target, "--require-preflight", *selection)
            assert ready.returncode == 0, ready.stdout + ready.stderr
            receipt = receipt_from_output(ready.stdout, target=target)
            assert (
                receipt.config == ctx.new_env["generation"]
                and receipt.components["config"] == "ready"
                and receipt.components["schedule-manager"] == "ready"
            )

            receipt_path = home / "updates" / "fleet-domain-receipt.json"
            receipt_path.unlink()
            standalone = _refresh_probe(home, target, ctx.launch_repo, *selection)
            assert standalone.returncode == 0 and not receipt_path.exists()

            offline = resolve_bootstrap_config(
                {**boot_env, "MEIVA_GATEWAY_URL": closed_port_url()},
                home=home,
                now=ctx.instant + 120,
                tuning=BootstrapFetch(attempts=1),
            )
            assert (
                offline.source == "authorized_mirror"
                and offline.generation == ctx.new_env["generation"]
            )


def test_refresh_mirror_preserves_preflight_state_on_selection_mismatch(
    db_url: str, redis_url: str, tmp_path: Path
) -> None:
    bearer = "fixture-bearer-meiva-fleet-selection-mismatch"
    with _rotating_runner(db_url, redis_url, bearer=bearer, tmp_path=tmp_path) as ctx:
        prepared = _target_probe(
            ctx.home, "prepare", ctx.target, "--launch-repo", str(ctx.launch_repo), "--all-services"
        )
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
        expectation_path = ctx.home / "updates" / "fleet-supervision-expectation.json"
        receipt_path = ctx.home / "updates" / "fleet-domain-receipt.json"
        before_expectation_raw = expectation_path.read_text()
        before_receipt_raw = receipt_path.read_text()
        before_expectation = _expected_launch(expectation_path)

        ctx.served[0] = ctx.new_env
        different = ("--only-service", "schedule-manager")
        refreshed = _refresh_probe(ctx.home, ctx.target, ctx.launch_repo, *different)
        assert refreshed.returncode == 0 and "refreshed config" not in refreshed.stdout
        assert (
            read_config_mirror(
                home=ctx.home, bearer=bearer, machine_host="lin.fixture", now=ctx.instant + 1
            )
            == ctx.new_env
        )
        assert expectation_path.read_text() == before_expectation_raw
        assert receipt_path.read_text() == before_receipt_raw

        proof = _run_supervision(ctx.home, ctx.target, before_expectation, *different)
        assert proof.returncode == 1 and "no staged launch expectation" in proof.stdout

        ready = _target_probe(ctx.home, "ready", ctx.target, "--require-preflight", *different)
        assert ready.returncode == 0, ready.stdout + ready.stderr
        receipt = receipt_from_output(ready.stdout, target=ctx.target)
        assert "config generation changed" in receipt.components["config"]


def test_refresh_mirror_rejects_drifted_launch_digest_and_corrupt_expectation(
    db_url: str, redis_url: str, tmp_path: Path
) -> None:
    selection = ("--only-service", "schedule-manager")
    bearer = "fixture-bearer-meiva-fleet-digest-drift"
    with _rotating_runner(db_url, redis_url, bearer=bearer, tmp_path=tmp_path) as ctx:
        prepared = _target_probe(
            ctx.home, "prepare", ctx.target, "--launch-repo", str(ctx.launch_repo), *selection
        )
        assert prepared.returncode == 0, prepared.stdout + prepared.stderr
        expectation_path = ctx.home / "updates" / "fleet-supervision-expectation.json"
        receipt_path = ctx.home / "updates" / "fleet-domain-receipt.json"
        before_expectation_raw = expectation_path.read_text()
        before_receipt_raw = receipt_path.read_text()

        ctx.served[0] = ctx.new_env
        with (ctx.home / ".env").open("a") as env_file:
            _ = env_file.write("MEIVA_LOCAL_DRIFT=tampered\n")

        rejected = _refresh_probe(ctx.home, ctx.target, ctx.launch_repo, *selection)
        assert rejected.returncode == 1 and "differs from expected" in rejected.stdout
        assert expectation_path.read_text() == before_expectation_raw
        assert receipt_path.read_text() == before_receipt_raw

        _ = expectation_path.write_text("{corrupt-json")
        corrupt = _refresh_probe(ctx.home, ctx.target, ctx.launch_repo, *selection)
        assert corrupt.returncode == 1 and "invalid staged launch expectation" in corrupt.stdout
        assert receipt_path.read_text() == before_receipt_raw
