"""Entrypoints launchd runs with the bare toolchain Python must import nothing outside the stdlib."""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import BaseModel

from meiva_meta_harness.entrypoints import node_entry, web_entry
from meiva_meta_harness.entrypoints.node_entry import build_entry_env, resolve_entry_target

_DEPLOY = Path(web_entry.__file__).resolve().parent
_NODE_ENTRY = Path(node_entry.__file__).resolve()
_WEB_ENTRY = _DEPLOY / "web_entry.py"
_ENTRIES = (_NODE_ENTRY, _WEB_ENTRY)
_RELEASE_FIXTURE = (
    Path(__file__).resolve().parents[3]
    / "meiva_meta_harness"
    / "host"
    / "tests"
    / "fixtures"
    / "release_record_cases.json"
)


class _RecordCase(BaseModel):
    name: str
    text: str
    expected: dict[str, object] | None = None


class _RecordFixture(BaseModel):
    valid_cases: list[_RecordCase]
    invalid_cases: list[_RecordCase]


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


def test_node_entry_refuses_a_missing_host_home(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_NODE_ENTRY)],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0
    assert "--home" in done.stderr


def test_web_entry_refuses_a_missing_host_home(tmp_path: Path) -> None:
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_WEB_ENTRY)],
        env={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0
    assert "--home" in done.stderr


def test_node_entry_resolves_without_repo_imports(tmp_path: Path) -> None:
    from meiva_meta_harness.entrypoints.node_entry import resolve_entry_target

    release = tmp_path / "releases" / "r1"
    module_dir = release / "meiva_meta_harness" / "agent_host" / "invocation" / "host_runtime"
    module_dir.mkdir(parents=True)
    python = release / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    _ = python.write_text("", encoding="utf-8")
    (python.parents[1] / "pyvenv.cfg").touch()
    (tmp_path / "current").symlink_to(release)
    _ = (tmp_path / "host.json").write_text("{}", encoding="utf-8")
    _python, cmd, _root = resolve_entry_target(tmp_path)
    assert str((tmp_path / "host.json").resolve()) in cmd


def test_web_entry_requires_the_selected_release_build(tmp_path: Path) -> None:
    (tmp_path / "current" / "ui" / "web").mkdir(parents=True)
    with pytest.raises(FileNotFoundError, match=r"Missing Next\.js build manifest"):
        _ = web_entry.resolve_web_target(tmp_path)


def test_node_entry_module_and_web_entry_current_tree(tmp_path: Path) -> None:
    home = tmp_path / "home"
    release = home / "releases" / "r"
    (release / "meiva_meta_harness" / "demo").mkdir(parents=True)
    (release / "meiva_meta_harness" / "demo" / "daemon.py").write_text("")
    (release / ".venv" / "bin").mkdir(parents=True)
    (release / ".venv" / "bin" / "python").write_text("")
    (release / ".venv" / "pyvenv.cfg").touch()
    (home / "current").symlink_to(release)
    _py, cmd, root = node_entry.resolve_entry_target(
        home, module="meiva_meta_harness.demo.daemon", extra_args=["--cdp-port", "9222"]
    )
    assert cmd[1:] == [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.demo.daemon",
        "--cdp-port",
        "9222",
    ]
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


def test_web_entry_release_reader_matches_the_shared_record_cases(tmp_path: Path) -> None:
    fixture = _RecordFixture.model_validate_json(_RELEASE_FIXTURE.read_text(encoding="utf-8"))
    marker = tmp_path / ".meiva-release.json"
    for case in fixture.valid_cases:
        _ = marker.write_text(case.text, encoding="utf-8")
        expected = case.expected
        assert expected is not None
        assert web_entry.release_commit(marker) == expected["commit"], case.name
    for case in fixture.invalid_cases:
        _ = marker.write_text(case.text, encoding="utf-8")
        with pytest.raises((TypeError, ValueError)):
            _ = web_entry.release_commit(marker)


def test_node_entry_sets_release_path_and_host_home_without_overloading_meiva_home(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    release = home / "releases" / "r1"
    module = release / "meiva_meta_harness" / "agent_host" / "invocation" / "host_runtime"
    module.mkdir(parents=True)
    (module / "__init__.py").write_text("", encoding="utf-8")
    (home / "releases").mkdir(parents=True, exist_ok=True)
    python = release / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    output = tmp_path / "node-entry.out"
    _ = python.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$MEIVA_NODE_HOME" "$MEIVA_HOME" "$PYTHONPATH" "$*" > "{output}"\n',
        encoding="utf-8",
    )
    python.chmod(0o755)
    (python.parents[1] / "pyvenv.cfg").touch()
    (home / "current").symlink_to(release)
    config = home / "host.json"
    _ = config.write_text("{}", encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [sys.executable, "-I", str(_NODE_ENTRY), "--home", str(home), "--config", str(config)],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "MEIVA_NODE_HOME": "/wrong/host",
            "PYTHONPATH": "/wrong/source",
            "MEIVA_HOME": str(tmp_path / "meiva"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = output.read_text(encoding="utf-8").splitlines()
    assert lines[0] == str(home.resolve())
    assert lines[1] == str(tmp_path / "meiva")
    assert lines[2] == ""
    assert lines[3].startswith(
        "-I -B -X utf8 -m meiva_meta_harness.deploy_tools.composition.host_runtime"
    )


def test_web_entry_keeps_the_recipe_environment_and_adds_the_release_fact(
    tmp_path: Path,
) -> None:
    home = tmp_path / "host"
    release = home / "releases" / "r1"
    web = release / "ui" / "web"
    (web / ".next").mkdir(parents=True)
    (web / ".next" / "BUILD_ID").write_text("b1", encoding="utf-8")
    next_cli = web / "node_modules" / "next" / "dist" / "bin" / "next"
    next_cli.parent.mkdir(parents=True)
    next_cli.write_text("", encoding="utf-8")
    _ = (release / ".meiva-release.json").write_text(
        json.dumps(
            {
                "schema": "meiva-source-release/v1",
                "commit": "a" * 40,
                "code_version": 1,
                "committed_at": "2026-01-01T00:00:00Z",
            }
        ),
        encoding="utf-8",
    )
    (home / "current").symlink_to(release)
    node = tmp_path / "node"
    output = tmp_path / "web-entry.out"
    _ = node.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$NODE_ENV" "$NEXT_TELEMETRY_DISABLED" "$MEIVA_NODE_GATEWAY_URL" '
        f'"$MEIVA_WEB_RELEASE" "$MEIVA_HOME" > "{output}"\n',
        encoding="utf-8",
    )
    node.chmod(0o755)
    done = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-I",
            str(_WEB_ENTRY),
            "--home",
            str(home),
            "--port",
            "8290",
            "--gateway-port",
            "8280",
            "--host",
            "127.0.0.1",
            "--node-bin",
            str(node),
        ],
        env={
            "HOME": str(tmp_path),
            "PATH": "/usr/bin:/bin",
            "NODE_ENV": "production",
            "NEXT_TELEMETRY_DISABLED": "1",
            "MEIVA_NODE_GATEWAY_URL": "http://127.0.0.1:8280",
            "MEIVA_HOME": str(tmp_path / "meiva"),
        },
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    lines = output.read_text(encoding="utf-8").splitlines()
    assert lines == [
        "production",
        "1",
        "http://127.0.0.1:8280",
        "rel-" + "a" * 40,
        str(tmp_path / "meiva"),
    ]


def test_node_entry_dynamic_symlink(tmp_path: Path) -> None:
    home = tmp_path / "host"
    config = home / "host.json"
    home.mkdir()
    _ = config.write_text("{}", encoding="utf-8")

    rel_dir = home / "releases" / "v1"
    rel_dir.mkdir(parents=True)
    (rel_dir / ".venv/bin").mkdir(parents=True)
    (rel_dir / ".venv/pyvenv.cfg").touch()
    (rel_dir / ".venv/bin/python").touch()
    (home / "current").symlink_to(rel_dir)

    py_bin, cmd, resolved_src = resolve_entry_target(
        home, config=config, extra_args=("--browser-port", "8280")
    )
    assert py_bin.resolve() == (rel_dir / ".venv/bin/python").resolve()
    assert resolved_src == rel_dir.resolve()
    assert cmd[1:8] == [
        "-I",
        "-B",
        "-X",
        "utf8",
        "-m",
        "meiva_meta_harness.deploy_tools.composition.host_runtime",
        "--home",
    ]
    assert cmd[-2:] == ["--browser-port", "8280"]
    env = build_entry_env(
        {"PATH": "/usr/bin", "MEIVA_HOME": str(tmp_path / "meiva")},
        home=home,
    )
    assert "PYTHONPATH" not in env
    assert env["MEIVA_NODE_HOME"] == str(home.resolve())
    assert env["MEIVA_HOME"] == str(tmp_path / "meiva")
    assert "MEIVA_HOME" not in build_entry_env({}, home=home)
