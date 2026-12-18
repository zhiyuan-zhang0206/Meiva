from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from base.native_process.umask.masks import UNIT_UMASK
from services.agent_runner.host_deploy.plist import (
    SIDECAR_MODULES,
    deploy_plist_label,
    render_cloudflared_plist,
    render_deploy_plist,
    render_host_plist,
    render_sidecar_plist,
    render_web_plist,
)

# meiva:note
# launchd takes the mask as an integer, so owner-only is the decimal 63 and not the octal text.
_OWNER_ONLY = 63


def _umask(raw: bytes) -> object:
    loaded = object_of(plistlib.loads, raw)
    assert is_object_dict(loaded)
    return loaded["Umask"]


def test_the_host_plist_runs_its_unit_owner_only(tmp_path: Path) -> None:
    raw = render_host_plist(
        host_home=tmp_path,
        config_path=tmp_path / "host.json",
        user_home=tmp_path,
        entry_script=tmp_path / "bin" / "node_entry.py",
        python_bin=Path("/usr/bin/python3"),
        label="io.meiva.host.mini",
    )
    assert _umask(raw) == _OWNER_ONLY == UNIT_UMASK


def test_the_web_plist_runs_its_unit_owner_only(tmp_path: Path) -> None:
    raw = render_web_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        entry_script=tmp_path / "bin" / "web_entry.py",
        python_bin=Path("/usr/bin/python3"),
        label="io.meiva.web.mini",
    )
    assert _umask(raw) == _OWNER_ONLY


@pytest.mark.parametrize("kind", sorted(SIDECAR_MODULES))
def test_every_sidecar_plist_runs_its_unit_owner_only(tmp_path: Path, kind: str) -> None:
    raw = render_sidecar_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        entry_script=tmp_path / "bin" / "node_entry.py",
        python_bin=Path("/usr/bin/python3"),
        node_name="mini",
        kind=kind,
    )
    assert _umask(raw) == _OWNER_ONLY


def test_the_cloudflared_plist_runs_its_unit_owner_only(tmp_path: Path) -> None:
    raw = render_cloudflared_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        cloudflared_bin=Path("/opt/cloudflared"),
        config_path=tmp_path / "cloudflared" / "config.yml",
        node_name="mini",
    )
    assert _umask(raw) == _OWNER_ONLY


def test_the_deploy_plist_runs_its_unit_owner_only(tmp_path: Path) -> None:
    raw = render_deploy_plist(
        host_home=tmp_path,
        user_home=tmp_path,
        python_bin=Path("/usr/bin/python3"),
        source_root=tmp_path / "source",
        spec_path=tmp_path / "spec.json",
        release_id="rel-1",
        label=deploy_plist_label("mini", "rel-1"),
    )
    assert _umask(raw) == _OWNER_ONLY
