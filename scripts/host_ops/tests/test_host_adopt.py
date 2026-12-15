from __future__ import annotations

import json
import plistlib
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from scripts.host_ops.host_deploy.adopt import AdoptionSpec, apply_adoption
from scripts.host_ops.host_deploy.cli import main as cli_main
from scripts.host_ops.host_deploy.node_entry import resolve_entry_target
from scripts.host_ops.host_deploy.plist import (
    find_legacy_staging_paths,
    host_plist_label,
    render_host_plist,
    web_plist_label,
)
from scripts.host_ops.host_deploy.web_entry import resolve_web_target

_OBJ = TypeAdapter(dict[str, object])


def _seed_legacy_host_home(root: Path) -> Path:
    legacy = root / "legacy-node-home"
    rel = legacy / "releases" / "rel-599ea5d424"
    src = root / "repo-src"
    (src / "services" / "agent_runner" / "agent_host" / "invocation" / "owner_runtime").mkdir(
        parents=True
    )
    py = src / ".venv" / "bin" / "python"
    py.parent.mkdir(parents=True)
    _ = py.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    py.chmod(0o700)

    rel.mkdir(parents=True)
    (rel / "source").symlink_to(src)
    (rel / ".venv").symlink_to(src / ".venv")
    (legacy / "current").symlink_to(rel)
    _ = (legacy / "node.json").write_text('{"node":"macbook-air"}\n', encoding="utf-8")
    return legacy


def _seed_legacy_web_dir(root: Path) -> Path:
    web = root / "legacy-web-staging"
    (web / ".next").mkdir(parents=True)
    _ = (web / ".next" / "BUILD_ID").write_text("webbuild9876\n", encoding="utf-8")
    _ = (web / "REVISION").write_text("599ea5d424abcdef\n", encoding="utf-8")
    next_bin = web / "node_modules" / "next" / "dist" / "bin" / "next"
    next_bin.parent.mkdir(parents=True)
    _ = next_bin.write_text("#!/usr/bin/env node\n", encoding="utf-8")
    return web


def _seed_adoption_fixture(tmp_path: Path) -> tuple[AdoptionSpec, Path, Path, Path, Path]:
    user_home = tmp_path / "user"
    user_home.mkdir()
    host_home = user_home / ".meiva" / "host"
    agents_dir = user_home / "Library" / "LaunchAgents"
    agents_dir.mkdir(parents=True)

    node_bin = tmp_path / "usr" / "bin" / "node"
    node_bin.parent.mkdir(parents=True)
    _ = node_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    node_bin.chmod(0o700)

    legacy_host = _seed_legacy_host_home(tmp_path)
    legacy_web = _seed_legacy_web_dir(tmp_path)

    legacy_plist = agents_dir / "io.meiva.metaharness.live-cutover.ordinary.owner.plist"
    _ = legacy_plist.write_bytes(
        plistlib.dumps(
            {
                "Label": "io.meiva.metaharness.live-cutover.ordinary.owner",
                "WorkingDirectory": "/Users/zyonzhang/.codex/staging/metaharness/live-cutover/web-timeline-fix-20261215",
                "ProgramArguments": ["/opt/homebrew/bin/node", "./node_modules/next/dist/bin/next"],
            }
        )
    )
    existing_host_plist = agents_dir / "io.meiva.host.macbook-air.plist"
    _ = existing_host_plist.write_bytes(
        plistlib.dumps({"Label": "io.meiva.host.macbook-air", "ProgramArguments": ["/bin/old"]})
    )

    spec = AdoptionSpec(
        host_home=host_home,
        node_name="macbook-air",
        user_home=user_home,
        launch_agents_dir=agents_dir,
        python_bin=Path(sys.executable),
        node_bin=node_bin,
        legacy_host_home=legacy_host,
        legacy_web_dir=legacy_web,
        legacy_plists=(legacy_plist,),
    )
    return spec, host_home, node_bin, legacy_plist, existing_host_plist


def test_plist_validation_rejects_codex_staging_paths(tmp_path: Path) -> None:
    staging_home = tmp_path / ".codex" / "staging" / "metaharness"
    with pytest.raises(ValueError, match="legacy staging paths"):
        _ = render_host_plist(
            host_home=staging_home,
            config_path=staging_home / "node.json",
            user_home=tmp_path,
            entry_script=tmp_path / "node_entry.py",
            python_bin=Path(sys.executable),
            label=host_plist_label("macbook-air"),
        )


def test_adopt_dry_run_is_readonly_and_reports_warnings(tmp_path: Path) -> None:
    spec, host_home, _node_bin, _legacy_plist, _existing_host_plist = _seed_adoption_fixture(
        tmp_path
    )
    now = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)

    dry = apply_adoption(spec, now=now, dry_run=True)
    assert dry.dry_run is True
    assert not host_home.exists()
    assert len(dry.legacy_staging_warnings) == 1
    assert ".codex/staging" in dry.legacy_staging_warnings[0]


def test_adopt_apply_backs_up_and_migrates_layout(tmp_path: Path) -> None:
    spec, host_home, node_bin, legacy_plist, existing_host_plist = _seed_adoption_fixture(tmp_path)
    now = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)

    applied = apply_adoption(spec, now=now, dry_run=False)
    assert applied.dry_run is False
    backup_dir = Path(applied.backup_dir)
    assert (backup_dir / "plists" / legacy_plist.name).is_file()
    assert (backup_dir / "plists" / existing_host_plist.name).is_file()

    assert (host_home / "bin" / "node_entry.py").is_file()
    assert (host_home / "bin" / "web_entry.py").is_file()
    assert (host_home / "current").resolve() == (
        host_home / "releases" / "rel-599ea5d424"
    ).resolve()
    assert (host_home / "web" / "current").resolve() == (
        host_home / "web" / "releases" / "web-599ea5d424ab"
    ).resolve()
    _py, _host_cmd, _src = resolve_entry_target(host_home)
    _node, web_cmd, _web_root, build_id = resolve_web_target(host_home, node_bin=node_bin)
    assert build_id == "webbuild9876"
    assert web_cmd[1:] == [
        "./node_modules/next/dist/bin/next",
        "start",
        "-H",
        "127.0.0.1",
        "-p",
        "8290",
    ]


def test_adopt_apply_writes_clean_launchd_plists(tmp_path: Path) -> None:
    spec, _host_home, _node_bin, _legacy_plist, _existing_host_plist = _seed_adoption_fixture(
        tmp_path
    )
    now = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)

    applied = apply_adoption(spec, now=now, dry_run=False)
    host_plist_bytes = Path(applied.host_plist_path).read_bytes()
    web_plist_bytes = Path(applied.web_plist_path).read_bytes()
    assert not find_legacy_staging_paths(host_plist_bytes)
    assert not find_legacy_staging_paths(web_plist_bytes)

    host_plist = _OBJ.validate_python(plistlib.loads(host_plist_bytes))
    web_plist = _OBJ.validate_python(plistlib.loads(web_plist_bytes))
    assert host_plist["Label"] == host_plist_label("macbook-air")
    assert web_plist["Label"] == web_plist_label("macbook-air")
    web_env = web_plist["EnvironmentVariables"]
    assert isinstance(web_env, dict)
    assert web_env["NODE_ENV"] == "production"
    assert web_env["NEXT_TELEMETRY_DISABLED"] == "1"
    assert web_env["MEIVA_NODE_CHAT"] == "1"
    assert web_env["MEIVA_NODE_GATEWAY_URL"] == "http://127.0.0.1:8280"


def test_unified_cli_status_and_render_plist(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    home = tmp_path / "host"
    user_home = tmp_path / "user"
    home.mkdir()
    user_home.mkdir()
    assert cli_main(["status", "--host-home", str(home)]) == 0
    status_out = _OBJ.validate_python(json.loads(capsys.readouterr().out))
    assert status_out["host_home"] == str(home.resolve())
    assert status_out["node_entry_installed"] is False
    assert status_out["web_entry_installed"] is False

    assert (
        cli_main(
            [
                "web",
                "render-plist",
                "--host-home",
                str(home),
                "--user-home",
                str(user_home),
                "--node",
                "macmini",
            ]
        )
        == 0
    )
    rendered = capsys.readouterr().out.encode("utf-8")
    parsed = _OBJ.validate_python(plistlib.loads(rendered))
    assert parsed["Label"] == "io.meiva.web.macmini"
