from __future__ import annotations

import os
import plistlib
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.web_deploy import WebDeployer
from scripts.host_ops.host_deploy.web_entry import build_web_env, resolve_web_target

_OBJ = TypeAdapter(dict[str, object])


def _make_web_bundle(
    root: Path, name: str, *, build_id: str = "build-1234", nested: bool = False
) -> Path:
    base = root / name
    web_root = (base / "ui" / "web") if nested else base
    next_dir = web_root / ".next"
    next_dir.mkdir(parents=True)
    _ = (next_dir / "BUILD_ID").write_text(build_id + "\n", encoding="utf-8")
    next_bin = web_root / "node_modules" / "next" / "dist" / "bin" / "next"
    next_bin.parent.mkdir(parents=True)
    _ = next_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    _ = (web_root / "package.json").write_text('{"name":"meiva-frontend"}\n', encoding="utf-8")
    return base


def _make_node_bin(root: Path) -> Path:
    node_bin = root / "bin" / "node"
    node_bin.parent.mkdir(parents=True, exist_ok=True)
    _ = node_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node_bin.chmod(0o700)
    return node_bin


def test_web_entry_resolves_current_build_id_and_env(tmp_path: Path) -> None:
    home = tmp_path / "host"
    web_src = _make_web_bundle(tmp_path, "web-src", build_id="abc999")
    rel_dir = home / "web" / "releases" / "web-abc999"
    rel_dir.parent.mkdir(parents=True)
    rel_dir.symlink_to(web_src)
    (home / "web" / "current").symlink_to(rel_dir)
    node_bin = _make_node_bin(tmp_path)

    resolved_node, cmd, web_root, build_id = resolve_web_target(
        home,
        port=8290,
        path_lookup=lambda name: str(node_bin) if name == "node" else None,
    )
    assert resolved_node == node_bin.resolve()
    assert web_root == web_src.resolve()
    assert build_id == "abc999"
    assert cmd == [
        str(node_bin.resolve()),
        "./node_modules/next/dist/bin/next",
        "start",
        "-H",
        "127.0.0.1",
        "-p",
        "8290",
    ]

    env = build_web_env({"PATH": "/usr/bin"}, gateway_port=8280)
    assert env["NODE_ENV"] == "production"
    assert env["NEXT_TELEMETRY_DISABLED"] == "1"
    assert env["MEIVA_NODE_CHAT"] == "1"
    assert env["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:8280"


def test_web_entry_fails_closed_when_artifacts_missing(tmp_path: Path) -> None:
    home = tmp_path / "host"
    rel_dir = home / "web" / "releases" / "web-bad"
    (rel_dir / ".next").mkdir(parents=True)
    _ = (rel_dir / ".next" / "BUILD_ID").write_text("   \n", encoding="utf-8")
    (home / "web" / "current").symlink_to(rel_dir)

    with pytest.raises(ValueError, match=r"Empty Next\.js BUILD_ID"):
        _ = resolve_web_target(home, path_lookup=lambda _name: "/usr/local/bin/node")

    _ = (rel_dir / ".next" / "BUILD_ID").write_text("good-id\n", encoding="utf-8")
    with pytest.raises(FileNotFoundError, match="next"):
        _ = resolve_web_target(home, path_lookup=lambda _name: "/usr/local/bin/node")


def test_web_render_plist_has_production_env_and_clean_paths(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    node_bin = _make_node_bin(tmp_path)
    deployer = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        gateway_port=8280,
        label="io.meiva.web.macmini",
        uid=501,
    )
    entry_script = Path(__file__).resolve().parents[1] / "host_deploy" / "web_entry.py"
    raw = deployer.render_plist(entry_script=entry_script, node_bin=node_bin)
    parsed = _OBJ.validate_python(plistlib.loads(raw))
    assert parsed["Label"] == "io.meiva.web.macmini"
    env_vars = parsed["EnvironmentVariables"]
    assert isinstance(env_vars, dict)
    assert env_vars["NODE_ENV"] == "production"
    assert env_vars["NEXT_TELEMETRY_DISABLED"] == "1"
    assert env_vars["MEIVA_NODE_CHAT"] == "1"
    assert env_vars["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:8280"
    prog_args = parsed["ProgramArguments"]
    assert isinstance(prog_args, list)
    assert str(entry_script.resolve()) in prog_args
    assert "--node-bin" in prog_args


def test_web_stage_and_activate_probes_login(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    src1 = _make_web_bundle(tmp_path, "repo-v1", build_id="b1", nested=True)
    src2 = _make_web_bundle(tmp_path, "web-v2", build_id="b2")

    restarts: list[list[str]] = []
    probed_urls: list[str] = []

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        restarts.append(list(args))
        return 0, ""

    def pass_probe(url: str, _timeout: float) -> bool:
        probed_urls.append(url)
        return True

    deployer = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        gateway_port=8280,
        label="io.meiva.web.macbook-air",
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 13, 0, tzinfo=UTC),
        run_subprocess=fake_run,
        probe_url=pass_probe,
    )

    s1 = deployer.stage(src1, sha="aaaa111", copy_source=True)
    assert s1.release_id == "web-aaaa111"
    a1 = deployer.activate("web-aaaa111")
    assert a1.status == "active"
    assert (home / "web" / "current").resolve() == (
        home / "web" / "releases" / "web-aaaa111"
    ).resolve()
    assert probed_urls[-1] == "http://127.0.0.1:8290/login"
    assert restarts == [
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kickstart", "gui/501/io.meiva.web.macbook-air"],
    ]

    s2 = deployer.stage(src2, sha="bbbb222", copy_source=False)
    assert s2.release_id == "web-bbbb222"
    a2 = deployer.activate("web-bbbb222")
    assert a2.status == "active"
    assert (home / "web" / "current").resolve() == (
        home / "web" / "releases" / "web-bbbb222"
    ).resolve()
    assert (home / "web" / "previous").resolve() == (
        home / "web" / "releases" / "web-aaaa111"
    ).resolve()


def test_web_auto_rollback_preserves_previous_and_manual_rollback(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    src1 = _make_web_bundle(tmp_path, "web-v1", build_id="b1")
    src2 = _make_web_bundle(tmp_path, "web-v2", build_id="b2")
    src3 = _make_web_bundle(tmp_path, "web-v3", build_id="b3")

    restarts: list[list[str]] = []
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        restarts.append(list(args))
        return 0, ""

    healthy_deployer = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        gateway_port=8280,
        label="io.meiva.web.macbook-air",
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 13, 0, tzinfo=UTC),
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: True,
    )
    _ = healthy_deployer.stage(src1, sha="aaaa111")
    _ = healthy_deployer.activate("web-aaaa111")
    _ = healthy_deployer.stage(src2, sha="bbbb222")
    _ = healthy_deployer.activate("web-bbbb222")

    _ = healthy_deployer.stage(src3, sha="cccc333")
    restarts.clear()
    outcomes = iter([False, False, False, True])
    failing = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        gateway_port=8280,
        label="io.meiva.web.macbook-air",
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 13, 5, tzinfo=UTC),
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: next(outcomes, True),
    )
    with pytest.raises(RuntimeError, match="rolled back"):
        _ = failing.activate("web-cccc333", health_timeout_s=0.5, poll_s=0.25)

    assert (home / "web" / "current").resolve() == (
        home / "web" / "releases" / "web-bbbb222"
    ).resolve()
    assert (home / "web" / "previous").resolve() == (
        home / "web" / "releases" / "web-aaaa111"
    ).resolve()
    assert restarts == [
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kickstart", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kickstart", "gui/501/io.meiva.web.macbook-air"],
    ]
    status_doc = _OBJ.validate_json(
        (home / "state" / "deploy-runs" / "web-cccc333.json").read_bytes()
    )
    assert status_doc["status"] == "rolled_back"

    manual = healthy_deployer.rollback()
    assert manual.status == "rolled_back_manual"
    assert (home / "web" / "current").resolve() == (
        home / "web" / "releases" / "web-aaaa111"
    ).resolve()


def test_web_prune_keeps_newest_and_never_deletes_current_or_previous(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()

    def noop_run(
        _args: Sequence[str], _env: dict[str, str] | None = None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        return 0, ""

    deployer = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        uid=501,
        clock=lambda: datetime(2026, 12, 15, 13, 0, tzinfo=UTC),
        run_subprocess=noop_run,
        probe_url=lambda _url, _t: True,
    )

    for idx, sha in enumerate(["aaa1", "bbb2", "ccc3", "ddd4"]):
        src = _make_web_bundle(tmp_path, f"bundle-{sha}", build_id=sha)
        _ = deployer.stage(src, sha=sha)
        rel = home / "web" / "releases" / f"web-{sha}"
        os.utime(rel, (1_700_000_000 + idx * 100, 1_700_000_000 + idx * 100))

    _ = deployer.activate("web-aaa1")
    _ = deployer.activate("web-bbb2")

    res = deployer.prune(keep=1, dry_run=False)
    assert res.removed == ("web-ccc3",)
    assert not (home / "web" / "releases" / "web-ccc3").exists()
    assert (home / "web" / "releases" / "web-aaa1").exists()
    assert (home / "web" / "releases" / "web-bbb2").exists()
    assert (home / "web" / "releases" / "web-ddd4").exists()

    with pytest.raises(ValueError, match="keep must be >= 1"):
        _ = deployer.prune(keep=0)


def test_web_deploy_graceful_restart_on_activate_and_rollback(tmp_path: Path) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    src1 = _make_web_bundle(tmp_path, "web-v1", build_id="b1")
    src2 = _make_web_bundle(tmp_path, "web-v2", build_id="b2")

    calls: list[list[str]] = []
    running_pid: list[int | None] = [7701]
    mono = [0.0]

    def fake_run(
        args: Sequence[str], _env: dict[str, str] | None, *, cwd: Path | None = None
    ) -> tuple[int, str]:
        calls.append(list(args))
        if args[:2] == ["launchctl", "print"]:
            pid = running_pid[0]
            return (
                (0, f"\tstate = running\n\tpid = {pid}\n")
                if pid
                else (0, "\tstate = not running\n")
            )
        if args[:3] == ["launchctl", "kill", "SIGTERM"]:
            running_pid[0] = None
        elif args[:2] == ["launchctl", "kickstart"]:
            running_pid[0] = (running_pid[0] or 7701) + 1
        return 0, ""

    deployer = WebDeployer(
        home=home,
        user_home=user_home,
        port=8290,
        label="io.meiva.web.macbook-air",
        uid=501,
        monotonic=lambda: mono[0],
        sleep=lambda secs: mono.__setitem__(0, mono[0] + secs),
        run_subprocess=fake_run,
        probe_url=lambda _url, _t: True,
    )
    _ = deployer.stage(src1, sha="aaaa111")
    _ = deployer.activate("web-aaaa111")
    _ = deployer.stage(src2, sha="bbbb222")
    calls.clear()
    running_pid[0] = 7702
    _ = deployer.activate("web-bbbb222")
    assert calls == [
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kill", "SIGTERM", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kickstart", "gui/501/io.meiva.web.macbook-air"],
    ]

    calls.clear()
    running_pid[0] = 7703
    _ = deployer.rollback()
    assert calls == [
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kill", "SIGTERM", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "print", "gui/501/io.meiva.web.macbook-air"],
        ["launchctl", "kickstart", "gui/501/io.meiva.web.macbook-air"],
    ]
