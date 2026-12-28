"""A root of today stages and starts a release whose top-level package is `mmhr`, and goes back."""

from __future__ import annotations

import json
import plistlib
from collections.abc import Sequence
from pathlib import Path

import pytest

from base.host.env.process_lifecycle import DeployOperation
from base.native_process.loaded_commit import RELEASE_RECORD, ReleaseRecord
from meiva_meta_harness.host_deploy import RenderedUnit
from meiva_meta_harness.host_root.config import RootConfig, load_root_config
from meiva_meta_harness.host_root.staging import default_stage_steps

_SHA = "a" * 40
_OLD = ("meiva_meta_harness", "meiva-meta-harness")
_NEW = ("mmhr", "mmhr")


def _config(tmp_path: Path) -> RootConfig:
    host = tmp_path / "host"
    host.mkdir()
    deploy = {
        "python_bin": "/local/python",
        "uv_bin": "/local/uv",
        "host_label": "meiva.host.test",
        "meiva_home": str(tmp_path / "data"),
        "host": {"browser_session_db": str(host / "browser.sqlite3")},
    }
    _ = (host / "host.json").write_text(
        json.dumps({"node": "test", "cluster": "test", "deploy": deploy})
    )
    return load_root_config(host, user_home=tmp_path)


def _source(tmp_path: Path, package: str, distribution: str) -> Path:
    source = tmp_path / "source"
    (source / package).mkdir(parents=True)
    member = source / "packaging" / "runtime"
    member.mkdir(parents=True)
    _ = (member / "pyproject.toml").write_text(
        f'[project]\nname = "{distribution}"\n[project.scripts]\n'
        f'meiva = "{package}.cli.main:entry"\n'
    )
    return source


class _Release:
    """Stands in for uv and the staged interpreter, which has only the package of its release."""

    def __init__(self, config: RootConfig, package: str) -> None:
        self.config = config
        self.package = package
        self.synced: list[str] = []
        self.ran: list[str] = []

    def __call__(
        self,
        args: Sequence[str],
        env: dict[str, str] | None,
        /,
        *,
        cwd: Path | None = None,
        operation: DeployOperation = DeployOperation.PREFLIGHT,
    ) -> tuple[int, str]:
        del cwd, operation
        argv = list(args)
        if "sync" in argv:
            assert env is not None
            self.synced.append(argv[argv.index("--package") + 1])
            assert self.synced[-1] in argv[argv.index("--reinstall-package") :]
            venv = Path(env["UV_PROJECT_ENVIRONMENT"])
            (venv / "lib/python3.12/site-packages" / self.package).mkdir(parents=True)
            (venv / "bin").mkdir()
            (venv / "bin/python").touch()
            return 0, ""
        if "-m" in argv:
            self.ran.append(argv[argv.index("-m") + 1])
            _ = Path(argv[argv.index("--out") + 1]).write_text(self._units())
            return 0, ""
        script = argv[argv.index("-c") + 1]
        if "read_bootstrap_config" in script:
            self.ran.append(script)
            return 0, ""
        return 0, ReleaseRecord(_SHA, 1, "2026-12-20T00:00:00Z").to_json()

    def _units(self) -> str:
        home = self.config.host_home
        label = "meiva.host.test"
        arguments = ["/local/interpreter", f"{home}/bin/node_entry.py", "--home", str(home)]
        plist = plistlib.dumps({"Label": label, "ProgramArguments": arguments}).decode()
        unit = RenderedUnit(kind="host", label=label, plist=plist)
        return json.dumps({"units": [unit.model_dump()], "launchers": {}, "problems": {}})


@pytest.mark.parametrize(("package", "distribution"), [_OLD, _NEW])
def test_a_release_is_installed_and_checked_under_its_own_names(
    tmp_path: Path, package: str, distribution: str
) -> None:
    config = _config(tmp_path)
    source = _source(tmp_path, package, distribution)
    release = _Release(config, package)
    config.agents_dir.mkdir(parents=True)
    _ = (config.agents_dir / "meiva.bridge.local.plist").write_bytes(
        plistlib.dumps({"Label": "meiva.bridge.local", "ProgramArguments": ["/old/python"]})
    )
    steps = default_stage_steps()

    staged = steps.stage_host(source, "rel-new", _SHA, config, release)
    bridges = steps.stage_bridges(source, "rel-new", _SHA, config, release)

    assert (staged / RELEASE_RECORD).is_file()
    assert bridges == ("meiva.bridge.local",)
    assert release.synced == [distribution, distribution]
    preflight, module = release.ran
    assert module == f"{package}.deploy_tools"
    other = {"meiva_meta_harness", "mmhr"} - {package}
    assert f"import {package}.deploy_tools.composition.host_runtime" in preflight
    assert not any(name in preflight for name in other)
