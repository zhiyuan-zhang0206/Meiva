from __future__ import annotations

import os
import shlex
import sys
from dataclasses import dataclass
from pathlib import Path

import pytest

from cli.fleet_update.prestage import prestage_command
from cli.fleet_update.probes.collect import staged_probe_command
from cli.tests.fleet_update.fleet_update_cluster import git, run_host_shell, write_executable

_HARNESS = Path("base/host/env/harness")
_CONVERGENCE = """from types import SimpleNamespace
from base.host.env.harness.catalog import PIN

CommandResult = SimpleNamespace

def converge_local_harness_clis(*, user_home, **kwargs):
    installed = user_home / "claude-version"
    previous = installed.read_text()
    if previous == PIN:
        return SimpleNamespace(ok=True, updated=[])
    with (user_home / "installer-calls").open("a") as calls:
        calls.write(PIN + "\\n")
    installed.write_text(PIN)
    return SimpleNamespace(ok=True, updated=[
        SimpleNamespace(cli="claude", previous_version=previous, installed_version=PIN)
    ])
"""


@dataclass(frozen=True)
class _Host:
    home: Path
    source: Path
    target: str
    python: Path

    def run(self, command: str, **environ: str) -> tuple[int, str]:
        result = run_host_shell(
            ["bash", "-c", command],
            env={**os.environ, "HOME": str(self.home), "TMPDIR": str(self.home.parent), **environ},
        )
        return result.returncode, result.stdout + result.stderr


@pytest.fixture
def host(tmp_path: Path) -> _Host:
    home = tmp_path / "home"
    source = home / ".meiva/source"
    python = source / ".venv/bin/python"
    python.parent.mkdir(parents=True)
    write_executable(python, f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n')
    (source.parent / ".env").touch()
    (source / _HARNESS).mkdir(parents=True)
    for package in (Path("base"), Path("base/host"), _HARNESS.parent, _HARNESS):
        (source / package / "__init__.py").touch()
    (source / _HARNESS.parent / "dotenv_file.py").write_text(
        'def read_env_aliases(path): return {"MEIVA_MACHINE_SERVE_AGENT_RUNNER": "1"}\n'
    )
    (source / _HARNESS / "convergence.py").write_text(_CONVERGENCE)
    (source / "cli/fleet_update/probes").mkdir(parents=True)
    (source / "cli/database").mkdir()
    (source / "base/native_process").mkdir()
    for name in (
        "cli/__init__.py",
        "cli/database/runtime.py",
        "base/native_process/loaded_commit.py",
    ):
        (source / name).touch()
    (source / "cli/fleet_update/probes/readiness.py").write_text(
        "from base.host.env.harness.catalog import PIN\n"
    )
    (source / "cli/fleet_update/probes/__main__.py").write_text(
        "import base.native_process.loaded_commit\n"
        "import cli.database.runtime\n"
        "from .readiness import PIN\n"
        "def main(argv, *, read): print(PIN, *argv); return 0\n"
    )
    (source / "ui/web").mkdir(parents=True)
    for path in (
        "pyproject.toml",
        "uv.lock",
        ".python-version",
        "ui/web/package.json",
        "ui/web/pnpm-lock.yaml",
    ):
        (source / path).touch()
    git(source, "init", "-q")
    catalog = source / _HARNESS / "catalog.py"
    catalog.write_text('PIN = "2.1.322"\n')
    git(source, "add", "--all", "--", ".", ":(exclude).venv")
    git(source, "commit", "-qm", "serving 322")
    catalog.write_text('PIN = "2.1.346"\n')
    git(source, "commit", "-qam", "target 346")
    target = git(source, "rev-parse", "HEAD")
    git(source, "checkout", "-q", "--detach", "HEAD^")
    return _Host(home, source, target, python)


@pytest.mark.parametrize("installed", ("2.1.346", "2.1.322"))
def test_prestage_uses_target_catalog_even_while_serving_old_source(
    host: _Host, installed: str
) -> None:
    (host.home / "claude-version").write_text(installed)
    code, output = host.run(prestage_command(host.target), PYTHONPATH=str(host.source))
    assert code == 0, output
    assert (host.home / "claude-version").read_text() == "2.1.346", output
    calls = host.home / "installer-calls"
    if installed == "2.1.346":
        assert not calls.exists()
    else:
        assert calls.read_text() == "2.1.346\n"
    code, output = host.run(staged_probe_command(host.target, "prepare"))
    assert code == 0, output
    assert output.splitlines()[-1] == f"2.1.346 prepare {host.target}"


@pytest.mark.parametrize("stage", ("harness", "readiness"))
def test_staged_commands_refuse_a_catalog_preloaded_from_serving_source(
    host: _Host, stage: str
) -> None:
    (host.home / "claude-version").write_text("2.1.346")
    preload = (
        "import sys; "
        f"sys.path.insert(0, {str(host.source)!r}); "
        "import base.host.env.harness.catalog; "
        "sys.path.pop(0); "
        "program = sys.argv.pop(1); "
        "exec(program)"
    )
    write_executable(
        host.python,
        "#!/bin/sh\n"
        '[ "$1" = -I ] && [ "$2" = -c ] || exit 80\n'
        "shift 2\n"
        f'exec {shlex.quote(sys.executable)} -I -c {shlex.quote(preload)} "$@"\n',
    )
    command = (
        prestage_command(host.target)
        if stage == "harness"
        else staged_probe_command(host.target, "prepare")
    )
    code, output = host.run(command)
    assert code != 0
    assert "base.host.env.harness.catalog loaded outside target" in output
    assert (host.home / "claude-version").read_text() == "2.1.346"
    assert not (host.home / "installer-calls").exists()


@pytest.mark.parametrize("dependency", ("target", "incompatible", "missing"))
def test_prestage_uses_staged_interpreter_when_the_lock_changes(
    host: _Host, dependency: str
) -> None:
    serving = git(host.source, "rev-parse", "HEAD")
    git(host.source, "checkout", "-q", "--detach", host.target)
    (host.source / "uv.lock").write_text("target lock")
    (host.source / _HARNESS / "convergence.py").write_text(
        "from fixture_dependency import TARGET_DEPENDENCY\n" + _CONVERGENCE
    )
    git(host.source, "commit", "-qam", "target dependency change")
    target = git(host.source, "rev-parse", "HEAD")
    git(host.source, "checkout", "-q", "--detach", serving)
    (host.home / "claude-version").write_text("2.1.322")
    bin_dir = host.home / "bin"
    deps = host.home / "dependencies"
    bin_dir.mkdir()
    deps.mkdir()
    if dependency == "target":
        (deps / "fixture_dependency.py").write_text("TARGET_DEPENDENCY = True\n")
    else:
        (deps / "fixture_dependency.py").write_text("OLD_DEPENDENCY = True\n")
    preload = f"import sys; sys.path.append({str(deps)!r}); exec(sys.argv.pop(1))"
    staged = write_executable(
        bin_dir / "staged-python",
        "#!/bin/sh\n"
        "shift 2\n"
        f'exec {shlex.quote(sys.executable)} -I -c {shlex.quote(preload)} "$@"\n',
    )
    install_python = (
        ""
        if dependency == "missing"
        else f'cp {shlex.quote(str(staged))} "$UV_PROJECT_ENVIRONMENT/bin/python"\n'
    )
    write_executable(
        bin_dir / "uv",
        "#!/bin/sh\n"
        'mkdir -p "$UV_PROJECT_ENVIRONMENT/bin" || exit 81\n'
        'rm -f "$UV_PROJECT_ENVIRONMENT/bin/python"\n'
        f"{install_python}",
    )

    code, output = host.run(prestage_command(target), PATH=f"{bin_dir}:{os.environ['PATH']}")
    calls = host.home / "installer-calls"
    if dependency == "target":
        assert code == 0, output
        assert calls.read_text() == "2.1.346\n"
        assert (host.home / "claude-version").read_text() == "2.1.346"
    else:
        assert code != 0
        assert not calls.exists()
        assert (host.home / "claude-version").read_text() == "2.1.322"
