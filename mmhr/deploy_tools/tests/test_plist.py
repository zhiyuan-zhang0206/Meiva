from __future__ import annotations

import json
import os
import plistlib
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from mmhr.deploy_tools.plist import run_host_preflight, validate_rendered_unit
from mmhr.host_deploy.config import HostUnitConfig, LocalDeployConfig
from mmhr.host_deploy.plist import make_unit_context, render_unit_content

_PREFIX = (
    "/test/MeivaPermissionsHelper.app/Contents/MacOS/MeivaPermissionsHelper",
    "--run",
    "--",
)


@pytest.mark.parametrize("kind", ["host", "web", "mcp-daemon"])
def test_preflight_parses_the_payload_of_a_wrapped_unit(tmp_path: Path, kind: str) -> None:
    deploy = LocalDeployConfig(
        python_bin=Path("/bin/python"),
        uv_bin=Path("/bin/uv"),
        host_label="meiva.host.test",
        web_label="meiva.web.test",
        node_bin=Path("/bin/node"),
        pnpm_bin=Path("/bin/pnpm"),
        web_port=8100,
        browser_port=8101,
        host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
    )
    ctx = make_unit_context(
        host_home=tmp_path,
        user_home=tmp_path,
        config_path=tmp_path / "host.json",
        node="test",
        deploy=deploy,
        agents_dir=tmp_path / "LaunchAgents",
    )
    bare = render_unit_content(kind, ctx)
    validate_rendered_unit(kind, bare, ctx, uid=501)
    plist = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(bare))
    argv = TypeAdapter(list[str]).validate_python(plist["ProgramArguments"])
    plist["ProgramArguments"] = [*_PREFIX, *argv]
    validate_rendered_unit(kind, plistlib.dumps(plist), ctx, uid=501)
    plist["ProgramArguments"] = [os.fsencode(_PREFIX[0]), *_PREFIX[1:], *argv]
    with pytest.raises(ValueError, match="invalid ProgramArguments"):
        validate_rendered_unit(kind, plistlib.dumps(plist), ctx, uid=501)
    plist["ProgramArguments"] = list(_PREFIX)
    with pytest.raises(ValueError, match="must contain an executable"):
        validate_rendered_unit(kind, plistlib.dumps(plist), ctx, uid=501)


@pytest.mark.parametrize(
    ("platform", "default_home", "provisioned", "wrapped"),
    [
        ("darwin", True, None, True),
        ("darwin", False, None, False),
        ("darwin", False, "app", True),
        ("darwin", False, "keychain", True),
        ("linux", True, None, False),
        ("linux", False, "app", False),
    ],
)
def test_preflight_selects_launcher_from_the_configured_home(
    tmp_path: Path, platform: str, default_home: bool, provisioned: str | None, wrapped: bool
) -> None:
    user_home = tmp_path / "user"
    user_home.mkdir()
    meiva_home = user_home / ".meiva" if default_home else tmp_path / "other-home"
    host_home = tmp_path / "host"
    host_home.mkdir()
    deploy = LocalDeployConfig(
        python_bin=Path("/bin/sh"),
        uv_bin=Path("/bin/sh"),
        host_label="meiva.host.test",
        browser_port=8101,
        meiva_home=None if default_home else meiva_home,
        host=HostUnitConfig(browser_session_db=tmp_path / "sessions.sqlite3"),
    )
    _ = (host_home / "host.json").write_text(
        json.dumps({"node": "test", "cluster": "test", "deploy": deploy.model_dump(mode="json")})
    )
    bundle = meiva_home / "helper" / "MeivaPermissionsHelper.app"
    if provisioned == "app":
        bundle.mkdir(parents=True)
    elif provisioned == "keychain":
        bundle.parent.mkdir(parents=True)
        (bundle.parent / "signing.keychain-db").touch()
    launcher = bundle / "Contents" / "MacOS" / "MeivaPermissionsHelper"

    units = run_host_preflight(host_home, user_home=user_home, uid=501, platform=platform)

    assert not launcher.exists()
    host = next(unit for unit in units.units if unit.kind == "host")
    plist = TypeAdapter(dict[str, object]).validate_python(plistlib.loads(host.plist.encode()))
    argv = TypeAdapter(list[str]).validate_python(plist["ProgramArguments"])
    prefix = [str(launcher.resolve()), "--run", "--"] if wrapped else []
    assert argv[: len(prefix) + 2] == [
        *prefix,
        str(Path("/bin").resolve() / "sh"),
        str(host_home.resolve() / "bin" / "node_entry.py"),
    ]
