from __future__ import annotations

import os
import plistlib
from pathlib import Path

import pytest
from pydantic import TypeAdapter

from meiva_meta_harness.deploy_tools.plist import validate_rendered_unit
from meiva_meta_harness.host_deploy.config import HostUnitConfig, LocalDeployConfig
from meiva_meta_harness.host_deploy.plist import make_unit_context, render_unit_content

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
