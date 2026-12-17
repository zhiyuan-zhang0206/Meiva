from __future__ import annotations

import dataclasses
import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.cluster_token import (
    MANAGED_BIRTHS,
    TOKEN_FILE_NAME,
    choose_cluster_token,
    plan_config_files,
    plan_host_config,
    read_held_token,
    write_private,
)
from scripts.host_ops.host_deploy.cutover_bootstrap import (
    Ops,
    apply_target,
    cutover_script,
    plan_target,
)
from scripts.host_ops.tests.test_cutover_bootstrap import (
    _fake_ops,  # pyright: ignore[reportPrivateUsage]
    _fake_tools,  # pyright: ignore[reportPrivateUsage]
    _seed_release_tree,  # pyright: ignore[reportPrivateUsage]
    _target,  # pyright: ignore[reportPrivateUsage]
    _write_plist,  # pyright: ignore[reportPrivateUsage]
)

_OBJ = TypeAdapter(dict[str, object])
_TOKEN = "c" * 43
_CONFIG: dict[str, object] = {
    "node": "mini",
    "port": 18281,
    "operator_peer_grants": [{"payload": "{}", "signature": "00"}],
    "machine_schedule_peer_grants": [{"payload": "{}", "signature": "01"}],
    "peer": {"port": 18282, "node_key_file": "/h/node-key", "endpoints": {"air": "http://a"}},
}


def test_plan_removes_grants_and_points_the_peer_at_the_token_file() -> None:
    plan = plan_host_config("host.json", json.dumps(_CONFIG).encode(), "/h/")
    assert plan.changes == (
        "remove operator_peer_grants",
        "remove machine_schedule_peer_grants",
        "set peer.cluster_token_file",
    )
    assert plan.token_path == f"/h/{TOKEN_FILE_NAME}"
    assert plan.rendered is not None
    rendered = _OBJ.validate_json(plan.rendered)
    assert "operator_peer_grants" not in rendered
    assert "machine_schedule_peer_grants" not in rendered
    assert _OBJ.validate_python(rendered["peer"])["cluster_token_file"] == plan.token_path
    assert list(rendered) == ["node", "port", "peer"]
    again = plan_host_config("host.json", plan.rendered, "/h")
    assert (again.changes, again.rendered, again.token_path) == ((), None, plan.token_path)
    assert _TOKEN not in json.dumps(plan.report())


def test_plan_keeps_an_existing_token_path_and_skips_hosts_without_a_peer() -> None:
    peer = {"port": 18282, "node_key_file": "/h/node-key", "cluster_token_file": "/h/own.token"}
    kept = plan_host_config("host.json", json.dumps({"node": "x", "peer": peer}).encode(), "/h")
    assert (kept.token_path, kept.changes, kept.rendered) == ("/h/own.token", (), None)
    solo = plan_host_config("node.json", b'{"node":"x","operator_peer_grants":[]}', "/h")
    assert (solo.token_path, solo.changes) == (None, ("remove operator_peer_grants",))


def test_one_token_is_reused_minted_once_or_refused_when_targets_disagree() -> None:
    minted: list[str] = []

    def mint() -> str:
        minted.append(_TOKEN)
        return _TOKEN

    assert choose_cluster_token([None, "h" * 40, "h" * 40], mint) == "h" * 40
    assert minted == []
    assert choose_cluster_token([None, None], mint) == _TOKEN
    assert minted == [_TOKEN]
    with pytest.raises(RuntimeError, match="different cluster tokens"):
        _ = choose_cluster_token(["h" * 40, "i" * 40], mint)
    with pytest.raises(RuntimeError, match="token format"):
        _ = choose_cluster_token([], lambda: "short")


def test_private_write_is_mode_0600_and_keeps_the_value_off_the_command_line(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    scripts: list[str] = []
    real = Ops(target)

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        scripts.append(script)
        return real.sh(script, stdin)

    ops = Ops(target, runner=runner)
    path = tmp_path / "home" / TOKEN_FILE_NAME
    write_private(ops, str(path), _TOKEN.encode())
    assert path.read_text(encoding="ascii") == _TOKEN
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert all(_TOKEN not in script for script in scripts)
    assert read_held_token(ops, str(path)) == _TOKEN
    assert read_held_token(ops, str(tmp_path / "missing")) is None


def test_apply_sends_the_token_only_on_stdin_to_the_configured_path(tmp_path: Path) -> None:
    target = _target(tmp_path)
    home = Path(target.host_home)
    home.mkdir(parents=True)
    _ = (home / "host.json").write_text(json.dumps(_CONFIG), encoding="utf-8")
    plan = plan_target(_fake_ops(target, tmp_path), target)
    assert plan.host_config is not None
    calls: list[tuple[str, bytes]] = []

    def runner(script: str, stdin: bytes) -> tuple[int, bytes]:
        calls.append((script, stdin))
        return (0, str(tmp_path).encode()) if "getpwuid" in script else (0, b"")

    bundle = tmp_path / "rel.bundle"
    _ = bundle.write_bytes(b"bundle")
    report = apply_target(
        Ops(target, runner=runner),
        target,
        plan,
        sha="a" * 40,
        rid="rel-new",
        bundle=bundle,
        detached_local=False,
        cluster_token=_TOKEN,
    )
    token_writes = [s for s, data in calls if data == _TOKEN.encode()]
    assert len(token_writes) == 1
    assert f"{home}/{TOKEN_FILE_NAME}" in token_writes[0]
    assert "chmod 600" in token_writes[0]
    assert all(_TOKEN not in script for script, _ in calls)
    assert _TOKEN not in json.dumps(report)
    staged = [data for s, data in calls if "cutover-rel-new/host.json" in s]
    assert staged == [plan.host_config.rendered]


def _cutover(tmp_path: Path, config: bytes, managed: bytes | None = None) -> tuple[Path, str]:
    agents = tmp_path / "Library" / "LaunchAgents"
    target = dataclasses.replace(_target(tmp_path), health_timeout_s=2.0)
    _ = _write_plist(agents, "io.meiva.web.mini.plist", {"Label": "io.meiva.web.mini"})
    home = Path(target.host_home)
    home.mkdir(parents=True)
    _ = (home / "host.json").write_bytes(config)
    (home / "host.json").chmod(0o600)
    if managed is not None:
        (home / "state").mkdir()
        _ = (home / MANAGED_BIRTHS).write_bytes(managed)
    plan = plan_target(_fake_ops(target, tmp_path), target)
    stage = _seed_release_tree(home)
    assert plan.host_config is not None and plan.host_config.rendered is not None
    _ = (stage / "host.json").write_bytes(plan.host_config.rendered)
    if plan.managed_births is not None and plan.managed_births.rendered is not None:
        (stage / MANAGED_BIRTHS).parent.mkdir(parents=True, exist_ok=True)
        _ = (stage / MANAGED_BIRTHS).write_bytes(plan.managed_births.rendered)
    script = cutover_script(target, plan, [], str(agents), "a" * 40, "rel-new", str(tmp_path))
    return home, script


@pytest.mark.requires_host("darwin")
def test_cutover_installs_the_new_config_and_rollback_restores_the_backup(
    tmp_path: Path,
) -> None:
    original = json.dumps(_CONFIG).encode()
    home, script = _cutover(tmp_path, original)
    fake, _log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    installed = _OBJ.validate_json((home / "host.json").read_bytes())
    assert "operator_peer_grants" not in installed
    assert "machine_schedule_peer_grants" not in installed
    peer = _OBJ.validate_python(installed["peer"])
    assert peer["cluster_token_file"] == f"{home}/{TOKEN_FILE_NAME}"
    assert stat.S_IMODE((home / "host.json").stat().st_mode) == 0o600

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (fake / "curl").write_text("#!/bin/sh\nexit 22\n")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / "current").readlink() == Path("releases/rel-old")


@pytest.mark.requires_host("darwin")
def test_cutover_refuses_a_config_that_changed_since_the_plan(tmp_path: Path) -> None:
    home, script = _cutover(tmp_path, json.dumps(_CONFIG).encode())
    _ = (home / "host.json").write_text('{"node":"edited"}', encoding="utf-8")
    fake, log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    done = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert done.returncode != 0
    assert (home / "host.json").read_text(encoding="utf-8") == '{"node":"edited"}'
    assert (home / "current").readlink() == Path("releases/rel-old")
    assert not log.exists()


@pytest.mark.requires_host("darwin")
def test_registry_import_and_token_file_migrate_run_before_activation(
    tmp_path: Path,
) -> None:
    original = json.dumps(_CONFIG).encode()
    home, script = _cutover(tmp_path, original)
    fake, log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    args = (home / "registry-import.args").read_text(encoding="utf-8").splitlines()
    assert args == [
        f"-m scripts.host_ops.host_deploy host registry import --home {home}",
        f"-m scripts.host_ops.host_deploy host token-file migrate --home {home}",
    ]

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (home / "registry-import.args.fail").write_text("", encoding="utf-8")
    log.unlink()
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / "current").readlink() == Path("releases/rel-old")
    assert not log.exists()


def test_managed_births_snapshot_is_migrated_with_the_host_token_path() -> None:
    peer = {"port": 18282, "node_key_file": "/h/k", "cluster_token_file": "/h/own.token"}
    files = {
        "/h/host.json": json.dumps({"node": "mini", "peer": peer}).encode(),
        f"/h/{MANAGED_BIRTHS}": json.dumps(_CONFIG).encode(),
    }
    host, managed = plan_config_files(files.get, "/h")
    assert host is not None and host.rendered is None
    assert managed is not None and managed.rendered is not None
    assert managed.name == MANAGED_BIRTHS
    assert managed.token_path == "/h/own.token"  # noqa: S105 -- a path, not a secret
    snapshot = _OBJ.validate_json(managed.rendered)
    assert "operator_peer_grants" not in snapshot
    assert "machine_schedule_peer_grants" not in snapshot
    assert plan_config_files({"/h/host.json": b"{}"}.get, "/h")[1] is None


@pytest.mark.requires_host("darwin")
def test_managed_births_snapshot_is_installed_and_restored_with_host_json(
    tmp_path: Path,
) -> None:
    original, managed = json.dumps(_CONFIG).encode(), json.dumps({**_CONFIG, "agents": []}).encode()
    home, script = _cutover(tmp_path, original, managed)
    fake, _log = _fake_tools(tmp_path, healthy_sha="a" * 40)
    env = {**os.environ, "PATH": f"{fake}:/usr/bin:/bin"}
    ok = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert ok.returncode == 0, ok.stderr
    installed = _OBJ.validate_json((home / MANAGED_BIRTHS).read_bytes())
    assert "operator_peer_grants" not in installed
    assert _OBJ.validate_python(installed["peer"])["cluster_token_file"] == (
        f"{home}/{TOKEN_FILE_NAME}"
    )

    (home / "current").unlink()
    (home / "current").symlink_to("releases/rel-old")
    _ = (home / "host.json").write_bytes(original)
    _ = (home / MANAGED_BIRTHS).write_bytes(managed)
    _ = (home / "registry-import.args.fail").write_text("", encoding="utf-8")
    failed = subprocess.run(["sh", "-c", script], env=env, capture_output=True, check=False)  # noqa: S603
    assert failed.returncode != 0
    assert (home / "host.json").read_bytes() == original
    assert (home / MANAGED_BIRTHS).read_bytes() == managed
