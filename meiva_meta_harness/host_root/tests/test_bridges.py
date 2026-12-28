from __future__ import annotations

import json
import os
import plistlib
from dataclasses import replace
from pathlib import Path

import pytest

from base.host.system.launchd import render_unit_plist
from meiva_meta_harness.host_deploy import HostLayout
from meiva_meta_harness.host_deploy.tests.unit_fixture import HELPER_PREFIX
from meiva_meta_harness.host_root.bridges import (
    bridge_releases_dir,
    discover_bridges,
    prune_bridge_releases,
    referenced_bridge_releases,
)
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.staging import run_default_prune_steps

BRIDGE_LABEL = "meiva.bridge.demo.18"
NEW_SHA = "b" * 40


def _config(tmp_path: Path) -> RootConfig:
    host = tmp_path / "host"
    host.mkdir()
    _ = (host / "host.json").write_text(
        json.dumps(
            {
                "node": "demo",
                "cluster": "test",
                "deploy": {
                    "python_bin": "/opt/toolchain/bin/python",
                    "uv_bin": "/opt/toolchain/bin/uv",
                    "host_label": "meiva.host.demo",
                    "host": {"browser_session_db": str(host / "browser.sqlite3")},
                },
            }
        )
    )
    config = load_root_config(host, user_home=tmp_path)
    config.agents_dir.mkdir(parents=True)
    return config


def write_dummy_plist(agents_dir: Path, label: str, program_args: list[str]) -> Path:
    path = agents_dir / f"{label}.plist"
    raw = render_unit_plist(
        label=label,
        program_arguments=program_args,
        working_directory=agents_dir,
        stdout_path=agents_dir / f"{label}.out.log",
        stderr_path=agents_dir / f"{label}.err.log",
        environment={"HOME": str(agents_dir.parent)},
        lifecycle={"KeepAlive": True, "RunAtLoad": True},
    )
    _ = path.write_bytes(raw)
    return path


def test_bridge_discovery_validates_labels_and_prunes_releases(tmp_path: Path) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    plist = write_dummy_plist(agents, BRIDGE_LABEL, ["/old/interpreter", "--unit-arg", "18"])
    units = discover_bridges(agents).units
    assert len(units) == 1
    _ = plist.write_bytes(plistlib.dumps({"Label": "wrong.label", "ProgramArguments": ["/py"]}))
    broken = write_dummy_plist(agents, "meiva.bridge.other.19", ["/py"])
    _ = broken.write_text("<plist>", encoding="utf-8")
    found = discover_bridges(agents)
    assert found.units == ()
    assert [line.split(":")[0] for line in found.unreadable] == [BRIDGE_LABEL, broken.stem]
    assert "does not match" in found.unreadable[0]

    releases = bridge_releases_dir(tmp_path)
    for idx, name in enumerate(("rel-1", "rel-2", "rel-3", "rel-4")):
        entry = releases / name
        entry.mkdir(parents=True)
        os.utime(entry, (idx + 1, idx + 1))
    removed = prune_bridge_releases(tmp_path, protected_names={"rel-1"}, keep=1)
    assert set(removed) == {"rel-2", "rel-3"}
    assert (releases / "rel-1").is_dir()
    assert (releases / "rel-4").is_dir()


@pytest.mark.parametrize(
    "raw",
    [
        b"<plist><key>Label</key></plist>",
        b'<?xml version="1.0" encoding="no-such-encoding"?><plist><dict/></plist>',
        b"<plist><date>soon</date></plist>",
    ],
)
def test_a_damaged_bridge_plist_is_listed_and_keeps_every_bridge_release(
    tmp_path: Path, raw: bytes
) -> None:
    config = _config(tmp_path)
    layout = HostLayout(config.host_home)
    releases = bridge_releases_dir(config.meiva_home)
    names = ("rel-1", "rel-2", "rel-3", "rel-4")
    for age, name in enumerate(names):
        (releases / name).mkdir(parents=True)
        os.utime(releases / name, (age + 1, age + 1))
    plist = write_dummy_plist(config.agents_dir, BRIDGE_LABEL, ["/old/interpreter"])
    intact = plist.read_bytes()
    _ = plist.write_bytes(raw)
    found = discover_bridges(config.agents_dir)
    assert found.units == () and len(found.unreadable) == 1

    def prune() -> tuple[str, dict[str, str], list[str]]:
        summary = run_default_prune_steps(
            config=config,
            layout=layout,
            release_id="rel-new",
            sha=NEW_SHA,
            keep_staging=(),
        )
        return summary.status, summary.errors, sorted(path.name for path in releases.iterdir())

    status, errors, kept = prune()
    assert kept == list(names)
    assert status == "failed" and BRIDGE_LABEL in errors["bridges"]

    _ = plist.write_bytes(intact)
    status, errors, kept = prune()
    assert (status, errors) == ("ok", {}) and len(kept) < len(names)


def test_bridges_that_cannot_be_listed_are_not_taken_for_none(tmp_path: Path) -> None:
    config = _config(tmp_path)
    layout = HostLayout(config.host_home)
    releases = bridge_releases_dir(config.meiva_home)
    names = ["rel-1", "rel-2", "rel-3", "rel-4"]
    for name in names:
        (releases / name).mkdir(parents=True)

    def require_nothing_pruned(agents_dir: Path) -> None:
        (line,) = discover_bridges(agents_dir).unreadable
        assert line.startswith("bridges: ")
        summary = run_default_prune_steps(
            config=replace(config, agents_dir=agents_dir),
            layout=layout,
            release_id="rel-new",
            sha=NEW_SHA,
            keep_staging=(),
        )
        assert line in summary.errors["bridges"]
        assert sorted(path.name for path in releases.iterdir()) == names

    # Root may list every directory, so only the file is refused to everyone.
    a_file = tmp_path / "file"
    a_file.touch()
    require_nothing_pruned(a_file)
    if os.geteuid() != 0:
        config.agents_dir.chmod(0o000)
        try:
            require_nothing_pruned(config.agents_dir)
        finally:
            config.agents_dir.chmod(0o700)
    assert discover_bridges(tmp_path / "missing") == ((), ())


def test_wrapped_bridge_counts_the_interpreter_release(
    tmp_path: Path,
) -> None:
    agents = tmp_path / "LaunchAgents"
    agents.mkdir()
    releases = bridge_releases_dir(tmp_path)
    old = releases / "rel-old/.venv/bin/python"
    new = releases / "rel-new/.venv/bin/python"
    for interpreter in (old, new):
        interpreter.parent.mkdir(parents=True)
        interpreter.symlink_to("/usr/bin/python3")
    _ = write_dummy_plist(agents, BRIDGE_LABEL, [*HELPER_PREFIX, str(old), "--unit", "18"])
    found = discover_bridges(agents)
    assert not found.unreadable
    assert referenced_bridge_releases(tmp_path, agents) == {"rel-old"}
    _ = write_dummy_plist(agents, BRIDGE_LABEL, [*HELPER_PREFIX, str(new), "--unit", "18"])
    assert referenced_bridge_releases(tmp_path, agents) == {"rel-new"}
    _ = write_dummy_plist(agents, BRIDGE_LABEL, list(HELPER_PREFIX))
    assert not discover_bridges(agents).units
