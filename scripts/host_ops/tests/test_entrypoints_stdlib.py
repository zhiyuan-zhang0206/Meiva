"""Entrypoints launchd runs with the bare toolchain Python must import nothing outside the stdlib."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.host_ops.host_deploy import node_entry, web_entry

_DEPLOY = Path(__file__).resolve().parents[1] / "host_deploy"
_NODE_ENTRY = _DEPLOY / "node_entry.py"
_WEB_ENTRY = _DEPLOY / "web_entry.py"
_ENTRIES = (_NODE_ENTRY, _WEB_ENTRY)


def _imported_roots(path: Path) -> set[str]:
    roots: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            roots.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name}: relative import"
            roots.add((node.module or "").split(".")[0])
    return roots


@pytest.mark.parametrize("entry", _ENTRIES)
def test_entry_imports_only_stdlib(entry: Path) -> None:
    extra = _imported_roots(entry) - set(sys.stdlib_module_names)
    assert not extra, f"{entry.name} imports non-stdlib modules: {sorted(extra)}"


def test_node_entry_starts_isolated_without_pythonpath(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_NODE_ENTRY), "--help"],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_web_entry_starts_isolated_without_pythonpath(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_WEB_ENTRY), "--help"],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_node_entry_resolves_without_repo_imports(tmp_path: Path) -> None:
    from scripts.host_ops.host_deploy.node_entry import resolve_entry_target

    release = tmp_path / "releases" / "r1"
    module_dir = (
        release / "services" / "agent_runner" / "agent_host" / "invocation" / "host_runtime"
    )
    module_dir.mkdir(parents=True)
    python = release / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    _ = python.write_text("", encoding="utf-8")
    (tmp_path / "current").symlink_to(release)
    _ = (tmp_path / "node.json").write_text("{}", encoding="utf-8")
    _python, cmd, _root = resolve_entry_target(tmp_path)
    assert str((tmp_path / "node.json").resolve()) in cmd


def test_web_entry_ignores_source_tree_without_build(tmp_path: Path) -> None:
    from scripts.host_ops.host_deploy.web_entry import resolve_web_target

    (tmp_path / "current" / "ui" / "web").mkdir(parents=True)
    fallback = tmp_path / "web" / "releases" / "old"
    (fallback / ".next").mkdir(parents=True)
    _ = (fallback / ".next" / "BUILD_ID").write_text("b", encoding="utf-8")
    next_cli = fallback / "node_modules" / "next" / "dist" / "bin" / "next"
    next_cli.parent.mkdir(parents=True)
    _ = next_cli.write_text("", encoding="utf-8")
    (tmp_path / "web" / "current").symlink_to(fallback)
    node = tmp_path / "node"
    _ = node.write_text("", encoding="utf-8")
    node.chmod(0o755)
    _python, _cmd, web_root, _id = resolve_web_target(tmp_path, node_bin=node)
    assert web_root == fallback.resolve()


def test_node_entry_module_and_web_entry_current_tree(tmp_path: Path) -> None:
    home = tmp_path / "home"
    release = home / "releases" / "r"
    (release / "services" / "demo").mkdir(parents=True)
    (release / "services" / "demo" / "daemon.py").write_text("")
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").write_text("")
    (home / "current").symlink_to(release)
    _py, cmd, root = node_entry.resolve_entry_target(
        home, module="services.demo.daemon", extra_args=["--cdp-port", "9222"]
    )
    assert cmd[1:] == ["-m", "services.demo.daemon", "--cdp-port", "9222"]
    assert root == release.resolve()
    web = release / "ui" / "web"
    (web / ".next").mkdir(parents=True)
    (web / ".next" / "BUILD_ID").write_text("abc")
    next_cli = web / "node_modules" / "next" / "dist" / "bin" / "next"
    next_cli.parent.mkdir(parents=True)
    next_cli.write_text("")
    node = tmp_path / "node"
    node.write_text("")
    _bin, _cmd, web_root, build_id = web_entry.resolve_web_target(home, node_bin=node)
    assert web_root == web.resolve() and build_id == "abc"
    with pytest.raises(FileNotFoundError):
        _ = node_entry.resolve_entry_target(home, module="services.missing.daemon")


def _unit_home(tmp_path: Path, units: list[dict[str, object]], *, fmt: int = 1) -> Path:
    home = tmp_path / "home"
    release = home / "releases" / "r1"
    rendered = release / ".meiva-units.d" / "d1"
    rendered.mkdir(parents=True)
    _ = (rendered / "units.json").write_text(json.dumps({"format": fmt, "units": units}))
    (release / ".meiva-units").symlink_to(rendered)
    (home / "current").symlink_to(release)
    return home


def _spec(unit: str, instance: str | None = None, **fields: object) -> dict[str, object]:
    return {
        "unit": unit,
        "instance": instance,
        "argv": [sys.executable, "-c", "pass", "{release}", "{units}/f.yml"],
        "env": {"PYTHONPATH": "{release}", "X": "1"},
        "cwd": "{release}",
        **fields,
    }


def test_node_entry_unit_resolves_placeholders_from_one_release(tmp_path: Path) -> None:
    home = _unit_home(tmp_path, [_spec("host"), _spec("bridge", "agy.18", cwd="/")])
    release = (home / "releases" / "r1").resolve()
    argv, env, cwd = node_entry.resolve_unit(home, "host", None)
    assert argv[3:] == [str(release), f"{release}/.meiva-units.d/d1/f.yml"]
    assert env == {"PYTHONPATH": str(release), "X": "1"} and cwd == release
    assert node_entry.resolve_unit(home, "bridge", "agy.18")[2] == Path("/")


@pytest.mark.parametrize(
    ("unit", "instance", "error"),
    [("web", None, LookupError), ("bridge", None, LookupError), ("host", "x", LookupError)],
)
def test_node_entry_unit_fails_fast_on_a_missing_unit(
    tmp_path: Path, unit: str, instance: str | None, error: type[Exception]
) -> None:
    home = _unit_home(tmp_path, [_spec("host"), _spec("bridge", "agy.18")])
    with pytest.raises(error):
        _ = node_entry.resolve_unit(home, unit, instance)


@pytest.mark.parametrize(
    "spec",
    [
        _spec("host", argv=["python", "-c", "pass"]),
        _spec("host", argv=[]),
        _spec("host", env={"X": 1}),
        _spec("host", cwd=None),
    ],
)
def test_node_entry_unit_refuses_a_malformed_spec(tmp_path: Path, spec: dict[str, object]) -> None:
    with pytest.raises(ValueError, match="unit"):
        _ = node_entry.resolve_unit(_unit_home(tmp_path, [spec]), "host", None)


def test_node_entry_unit_refuses_another_format_or_no_units(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="format"):
        _ = node_entry.resolve_unit(_unit_home(tmp_path, [_spec("host")], fmt=2), "host", None)
    bare = tmp_path / "bare"
    (bare / "releases" / "r1").mkdir(parents=True)
    (bare / "current").symlink_to(bare / "releases" / "r1")
    with pytest.raises(FileNotFoundError):
        _ = node_entry.resolve_unit(bare, "host", None)


def test_node_entry_unit_execs_isolated(tmp_path: Path) -> None:
    probe = "import json, os, sys; print(json.dumps([os.getcwd(), os.environ['X'], sys.argv[1:]]))"
    spec = _spec("host", argv=[sys.executable, "-c", probe, "{release}"])
    home = _unit_home(tmp_path, [spec])
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_NODE_ENTRY), "--unit", "host", "--home", str(home)],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    release = str((home / "releases" / "r1").resolve())
    assert json.loads(done.stdout) == [release, "1", [release]]
