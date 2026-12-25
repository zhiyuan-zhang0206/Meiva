"""Real uv transport checks: immutable pins, host settings, and editable identity."""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from base.host.boundary.json_values import is_object_dict
from base.host.boundary.untyped import object_of
from meiva_meta_harness.cli import _python_index
from meiva_meta_harness.cli.tests.bootstrap._python_install_fixture import (
    PythonMirror,
    build_python_mirror,
)


@pytest.fixture
def python_mirror(tmp_path: Path) -> Iterator[PythonMirror]:
    yield from build_python_mirror(tmp_path)


def _settings(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {"HOME": str(tmp_path / "home"), "XDG_CONFIG_DIRS": str(tmp_path / "global")}
    return repo, env


def _pip_file(env: dict[str, str], content: str) -> Path:
    path = Path(env["HOME"]) / ".config/pip/pip.conf"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    return path


def test_machine_pip_index_is_reused_without_rewriting_config(tmp_path: Path) -> None:
    repo, env = _settings(tmp_path)
    path = _pip_file(env, "[global]\nindex-url = https://mirror.example/simple\n")
    original = path.read_bytes()
    assert (
        _python_index.python_index(repo, env, user_home=tmp_path / "user", platform="linux")
        == "https://mirror.example/simple"
    )
    assert path.read_bytes() == original


def test_multiple_indexes_fail_without_disclosing_values(tmp_path: Path) -> None:
    repo, env = _settings(tmp_path)
    env["UV_INDEX"] = "https://user:sentinel-secret@private.example/simple"
    with pytest.raises(ValueError) as caught:
        _python_index.python_index(repo, env, user_home=tmp_path / "user", platform="linux")
    assert "sentinel-secret" not in str(caught.value)


def test_fresh_mirror_install_preserves_graph_hashes_markers_and_editable(
    python_mirror: PythonMirror,
) -> None:
    result = python_mirror.install("--no-dev")
    assert result.returncode == 0, result.stderr
    actual = python_mirror.inspect()
    assert actual["packages"] == {
        "mirror-probe": "1.0.0",
        "probe-runtime": "1.0.0",
        "probe-transitive": "1.0.0",
    }
    assert Path(str(actual["file"])).resolve() == (python_mirror.repo / "mirror_probe.py").resolve()
    assert actual["direct"] == {"url": python_mirror.repo.as_uri(), "dir_info": {"editable": True}}
    assert any("probe_runtime-1.0.0" in p for p in python_mirror.requests)
    assert not any("probe-dev" in p or "probe-platform" in p for p in python_mirror.requests)
    build = object_of(json.loads, (python_mirror.repo / "build-proof.json").read_text())
    assert is_object_dict(build)
    prefix = build["prefix"]
    assert isinstance(prefix, str)
    assert Path(prefix) != python_mirror.repo / ".venv"
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def _declare_host_mirror_python(python_mirror: PythonMirror, tmp_path: Path) -> str:
    """Pin the running Python and name the mirror only in a host uv.toml.

    That host file selects the `uv venv --no-config` transport. Unpinned, uv
    takes the newest interpreter it finds.
    """
    declared = platform.python_version()
    (python_mirror.repo / ".python-version").write_text(f"{declared}\n")
    config = tmp_path / "xdg" / "uv" / "uv.toml"
    config.parent.mkdir(parents=True)
    config.write_text(f'[[index]]\nurl = "{python_mirror.index}"\ndefault = true\n')
    for key in ("UV_DEFAULT_INDEX", "UV_NO_CONFIG"):
        python_mirror.env.pop(key)
    base = Path(sys.base_prefix) / "bin"
    python_mirror.env.update(
        XDG_CONFIG_HOME=str(config.parents[1]),
        XDG_CONFIG_DIRS=str(tmp_path / "xdg-system"),
        PATH=f"{base}{os.pathsep}{python_mirror.env['PATH']}",
    )
    return declared


def _venv_python(python_mirror: PythonMirror) -> Path:
    return python_mirror.repo / ".venv" / "bin" / "python"


def _reported(python: Path) -> str:
    return subprocess.run(  # noqa: S603 — the disposable virtualenv interpreter
        [str(python), "-c", "import platform; print(platform.python_version())"],
        capture_output=True,
        text=True,
        timeout=20,
        check=True,
    ).stdout.strip()


def test_mirror_recreates_an_environment_whose_interpreter_misses_the_pin(
    python_mirror: PythonMirror, tmp_path: Path
) -> None:
    declared = _declare_host_mirror_python(python_mirror, tmp_path)
    assert python_mirror.install("--no-dev", explicit_python=False).returncode == 0
    venv = python_mirror.repo / ".venv"
    marker = venv / "marker"
    marker.write_text("old environment")
    # Its lib/pythonX.Y directory and pyvenv.cfg still name the pin; only the
    # interpreter's own report reveals the drift.
    [site] = venv.glob("lib/python*/site-packages")
    (site / "sitecustomize.py").write_text(
        "import platform\nplatform.python_version = lambda: '3.11.0'\n"
    )
    interpreter = _venv_python(python_mirror)
    assert _reported(interpreter) == "3.11.0"

    result = python_mirror.install("--no-dev", explicit_python=False)

    assert result.returncode == 0, result.stderr
    assert f"Python 3.11.0 -> {declared}" in result.stderr
    assert not marker.exists()
    assert _reported(interpreter) == declared
    assert python_mirror.inspect()["packages"]["probe-runtime"] == "1.0.0"
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def test_mirror_reuses_an_environment_on_the_declared_python(
    python_mirror: PythonMirror, tmp_path: Path
) -> None:
    _declare_host_mirror_python(python_mirror, tmp_path)
    assert python_mirror.install("--no-dev", explicit_python=False).returncode == 0
    marker = python_mirror.repo / ".venv" / "marker"
    marker.write_text("kept environment")
    (python_mirror.repo / ".venv" / "lib" / "python3.11").mkdir(parents=True)

    result = python_mirror.install("--no-dev", explicit_python=False)

    assert result.returncode == 0, result.stderr
    assert "Recreating" not in result.stderr
    assert marker.read_text() == "kept environment"


def test_venv_removal_refuses_a_link_out_of_the_checkout(tmp_path: Path) -> None:
    from meiva_meta_harness.cli.python_install import remove_checkout_venv

    repo = tmp_path / "repo"
    repo.mkdir()
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "keep").write_text("not the checkout's")
    (repo / ".venv").symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="Refusing to remove"):
        remove_checkout_venv(repo)
    assert (outside / "keep").read_text() == "not the checkout's"
    assert (repo / ".venv").is_symlink()


def test_update_keeps_installed_dev_packages_and_official_mode_accepts_same_lock(
    python_mirror: PythonMirror,
) -> None:
    assert python_mirror.install().returncode == 0
    assert "probe-dev" in python_mirror.inspect()["packages"]
    python_mirror.requests.clear()
    result = python_mirror.install("--no-dev", "--reinstall-package", "mirror-probe")
    assert result.returncode == 0, result.stderr
    assert "probe-dev" in python_mirror.inspect()["packages"]
    assert not any("probe-dev" in p for p in python_mirror.requests)
    python_mirror.env.update(UV_DEFAULT_INDEX="https://pypi.org/simple", UV_OFFLINE="true")
    result = python_mirror.install("--no-dev")
    assert result.returncode == 0, result.stderr
    assert "probe-dev" in python_mirror.inspect()["packages"]
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def test_stale_lock_preserves_runtime_when_python_version_has_changed(
    python_mirror: PythonMirror,
) -> None:
    official_index = False
    import re
    import subprocess

    assert python_mirror.install("--no-dev").returncode == 0
    before = python_mirror.inspect()
    venv = python_mirror.repo / ".venv"
    interpreter = venv / "bin" / "python"
    config = venv / "pyvenv.cfg"
    # Reproduce a managed interpreter alias advancing while this existing venv
    # still records its old patch version. Actual uv detects the mismatch.
    drifted, count = re.subn(
        r"(?m)^version_info = .+$", "version_info = 3.12.0", config.read_text()
    )
    assert count == 1
    config.write_text(drifted)
    manifest = python_mirror.repo / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace("probe-runtime==1.0.0", "probe-runtime==2.0.0")
    )
    python_mirror.env["UV_OFFLINE"] = "true"
    if official_index:
        python_mirror.env["UV_DEFAULT_INDEX"] = "https://pypi.org/simple"
    python_mirror.requests.clear()

    result = python_mirror.install("--no-dev", "--verbose", "--python", str(interpreter))

    assert result.returncode != 0
    imported = subprocess.run(  # noqa: S603 — the disposable virtualenv interpreter
        [
            str(interpreter),
            "-c",
            "import probe_runtime, probe_transitive; assert probe_runtime.VALUE == probe_transitive.VALUE == 1",
        ],
        env=python_mirror.env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert imported.returncode == 0, imported.stderr
    assert config.read_text() == drifted
    assert python_mirror.inspect() == before
    assert python_mirror.requests == []
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def test_contaminated_lock_is_refused_before_export_or_install(python_mirror: PythonMirror) -> None:
    contaminated = python_mirror.lock.replace(
        b"https://pypi.org/simple", python_mirror.index.encode()
    )
    (python_mirror.repo / "uv.lock").write_bytes(contaminated)
    result = python_mirror.install("--no-dev")
    assert result.returncode != 0
    assert "Noncanonical" in result.stderr
    assert not (python_mirror.repo / ".venv").exists()
    assert python_mirror.requests == []
    assert (python_mirror.repo / "uv.lock").read_bytes() == contaminated


def test_mirror_cannot_change_locked_artifact_bytes(
    python_mirror: PythonMirror,
) -> None:
    unsafe_hash_setting = True
    import zipfile

    with zipfile.ZipFile(python_mirror.wheel) as wheel:
        contents = {name: wheel.read(name) for name in wheel.namelist()}
    if unsafe_hash_setting:
        python_mirror.env["UV_NO_VERIFY_HASHES"] = "true"
    contents["probe_runtime.py"] += b"# tampered bytes\n"
    with zipfile.ZipFile(python_mirror.wheel, "w") as wheel:
        for name, data in contents.items():
            wheel.writestr(name, data)
    # A compromised mirror also changes its own advertised hash. The committed
    # lock's hash, not the mirror's metadata, must reject the modified wheel.
    index = python_mirror.wheel.parents[1] / "simple/probe-runtime/index.html"
    digest = hashlib.sha256(python_mirror.wheel.read_bytes()).hexdigest()
    index.write_text(
        f'<a href="../../packages/{python_mirror.wheel.name}#sha256={digest}">wheel</a>'
    )
    result = python_mirror.install("--no-dev")
    assert result.returncode != 0
    assert "hash" in result.stderr.lower()
    assert not (python_mirror.repo / "build-proof.json").exists()
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def test_malformed_pip_file_error_does_not_disclose_content(tmp_path: Path) -> None:
    repo, env = _settings(tmp_path)
    _pip_file(env, "index-url=https://user:sentinel-secret@private.example/simple\n")
    with pytest.raises(ValueError) as caught:
        _python_index.python_index(repo, env, user_home=tmp_path / "user", platform="linux")
    assert "sentinel-secret" not in str(caught.value)


def test_explicit_uv_config_is_not_reloaded_by_child_uv(python_mirror: PythonMirror) -> None:
    config = python_mirror.repo / "machine-uv.toml"
    config.write_text("this is deliberately invalid TOML\n")
    # An explicit index already won selection. The file must not override or
    # abort the child invocation: uv itself reads it even with --no-config.
    python_mirror.env["UV_CONFIG_FILE"] = str(config)
    result = python_mirror.install("--no-dev")
    assert result.returncode == 0, result.stderr
    assert any("probe_runtime-1.0.0" in p for p in python_mirror.requests)
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


def test_fresh_bootstrap_finds_checkout_code_with_safe_path(python_mirror: PythonMirror) -> None:
    import subprocess
    import sys

    from meiva_meta_harness.cli.tests.bootstrap._python_install_fixture import ROOT

    python_mirror.env["PYTHONSAFEPATH"] = "1"
    base_python = Path(sys.base_prefix) / "bin" / "python3"
    result = subprocess.run(  # noqa: S603 — managed Python and the trusted checkout entry point
        [
            "uv",
            "run",
            "--no-project",
            "--python",
            str(base_python),
            "python",
            str(ROOT / "meiva_meta_harness/cli/python_install.py"),
            "--repo",
            str(python_mirror.repo),
            "--python",
            sys.executable,
            "--no-dev",
        ],
        cwd=python_mirror.repo,
        env=python_mirror.env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert python_mirror.inspect()["direct"]["url"] == python_mirror.repo.as_uri()
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock


# meiva:note
# A git pin has no artifact hash, so the mirror install takes it out of the hash-checked
# requirements and installs it by the commit the lock names; every hashed pin, continuation lines
# included, stays in the file `--require-hashes` reads.
def test_a_git_pin_is_installed_apart_from_the_hashed_requirements() -> None:
    from meiva_meta_harness.cli import python_install

    exported = (
        "anyio==4.9.0 \\\n"
        "    --hash=sha256:aaaa\n"
        "    # via httpx\n"
        "meizel @ git+https://example.invalid/meizel@0123456789abcdef0123456789abcdef01234567\n"
        "zipp==3.23.0 \\\n"
        "    --hash=sha256:bbbb\n"
    )
    hashed, direct = python_install.split_direct_references(exported)
    assert direct == [
        ["meizel @ git+https://example.invalid/meizel@0123456789abcdef0123456789abcdef01234567"]
    ]
    assert hashed == (
        "anyio==4.9.0 \\\n    --hash=sha256:aaaa\n    # via httpx\n"
        "zipp==3.23.0 \\\n    --hash=sha256:bbbb\n"
    )


@pytest.mark.parametrize(
    ("line", "arguments"),
    [
        ("-e ./packaging/mh", ["--editable", "./packaging/mh"]),
        ("mh @ file:///checkout/packaging/mh", ["mh @ file:///checkout/packaging/mh"]),
    ],
)
def test_a_local_directory_is_installed_apart_from_the_hashed_requirements(
    line: str, arguments: list[str]
) -> None:
    from meiva_meta_harness.cli import python_install

    pinned = "anyio==4.9.0 \\\n    --hash=sha256:aaaa\n"
    hashed, direct = python_install.split_direct_references(f"{line}\n    # via meiva\n{pinned}")
    assert direct == [arguments]
    assert hashed == f"    # via meiva\n{pinned}"


@pytest.mark.parametrize(
    "exported",
    [
        "probe @ https://example.invalid/probe-1.0.0-py3-none-any.whl\n",
        "./vendor/probe-1.0.0-py3-none-any.whl \\\n    --hash=sha256:aaaa\n",
    ],
)
def test_a_remote_or_archive_requirement_never_leaves_the_hash_checked_file(exported: str) -> None:
    from meiva_meta_harness.cli import python_install

    assert python_install.split_direct_references(exported) == (exported, [])


# meiva:note
# The shape of this repository: a virtual root (`package = false`) whose workspace members are
# the local projects. The root has nothing to build, so only the members are installed.
def test_mirror_installs_workspace_members_of_a_virtual_root(python_mirror: PythonMirror) -> None:
    root = python_mirror.repo
    member = root / "packaging" / "probe"
    member.mkdir(parents=True)
    for name in ["pyproject.toml", "mirror_probe.py", "probe_backend.py"]:
        (root / name).rename(member / name)
    (root / "pyproject.toml").write_text("""[project]
name = "virtual-root"
version = "1.0.0"
requires-python = ">=3.12"
dependencies = ["mirror-probe"]
[tool.uv]
package = false
[tool.uv.workspace]
members = ["packaging/probe"]
[tool.uv.sources]
mirror-probe = { workspace = true }
""")
    lock = python_mirror.lock.decode().replace(
        'source = { editable = "." }', 'source = { editable = "packaging/probe" }'
    )
    lock = lock.replace(
        "\n[[package]]\n",
        """
[manifest]
members = ["mirror-probe", "virtual-root"]

[[package]]
name = "virtual-root"
version = "1.0.0"
source = { virtual = "." }
dependencies = [{ name = "mirror-probe" }]

[package.metadata]
requires-dist = [{ name = "mirror-probe", editable = "packaging/probe" }]

[[package]]
""",
        1,
    )
    (root / "uv.lock").write_text(lock)

    result = python_mirror.install("--no-dev")

    assert result.returncode == 0, result.stderr
    actual = python_mirror.inspect()
    assert set(actual["packages"]) == {"mirror-probe", "probe-runtime", "probe-transitive"}
    assert actual["direct"] == {"url": member.as_uri(), "dir_info": {"editable": True}}
    assert (root / "uv.lock").read_text() == lock


def test_offline_export_default_stops_without_retrying_online(python_mirror: PythonMirror) -> None:
    from meiva_meta_harness.cli import python_install

    calls: list[list[str]] = []

    def fake_run(
        argv: list[str], repo: Path, env: dict[str, str], *, discard_stdout: bool = False
    ) -> int:
        del repo, env, discard_stdout
        calls.append(argv)
        return 2

    rc = python_install.install(
        python_mirror.repo,
        no_dev=True,
        interpreter=sys.executable,
        run=fake_run,
        environment=python_mirror.env,
        user_home=python_mirror.repo.parent / "user",
        platform="linux",
    )
    assert rc == 2
    assert len(calls) == 1
    assert "--offline" in calls[0]
    assert "--locked" in calls[0]


def test_no_offline_export_tries_offline_first_then_retries_locked_online(
    python_mirror: PythonMirror,
) -> None:
    from meiva_meta_harness.cli import python_install

    calls: list[list[str]] = []

    def fake_run(
        argv: list[str], repo: Path, env: dict[str, str], *, discard_stdout: bool = False
    ) -> int:
        del repo, env, discard_stdout
        calls.append(argv)
        if argv[:2] == ["uv", "export"] and "--offline" in argv:
            return 2
        return 0

    rc = python_install.install(
        python_mirror.repo,
        no_dev=True,
        offline_export=False,
        interpreter=sys.executable,
        run=fake_run,
        environment={**python_mirror.env, "UV_DEFAULT_INDEX": "https://pypi.org/simple"},
        user_home=python_mirror.repo.parent / "user",
        platform="linux",
    )
    assert rc == 0
    export_calls = [argv for argv in calls if argv[:2] == ["uv", "export"]]
    assert len(export_calls) == 2
    assert "--locked" in export_calls[0] and "--offline" in export_calls[0]
    assert "--locked" in export_calls[1] and "--offline" not in export_calls[1]


def test_no_offline_export_skips_online_retry_when_offline_cache_is_warm(
    python_mirror: PythonMirror,
) -> None:
    from meiva_meta_harness.cli import python_install

    calls: list[list[str]] = []

    def fake_run(
        argv: list[str], repo: Path, env: dict[str, str], *, discard_stdout: bool = False
    ) -> int:
        del repo, env, discard_stdout
        calls.append(argv)
        return 0

    rc = python_install.install(
        python_mirror.repo,
        no_dev=True,
        offline_export=False,
        interpreter=sys.executable,
        run=fake_run,
        environment={**python_mirror.env, "UV_DEFAULT_INDEX": "https://pypi.org/simple"},
        user_home=python_mirror.repo.parent / "user",
        platform="linux",
    )
    assert rc == 0
    export_calls = [argv for argv in calls if argv[:2] == ["uv", "export"]]
    assert len(export_calls) == 1
    assert "--locked" in export_calls[0] and "--offline" in export_calls[0]


def test_stale_lock_with_no_offline_export_still_preserves_venv_and_lock(
    python_mirror: PythonMirror,
) -> None:
    manifest = python_mirror.repo / "pyproject.toml"
    manifest.write_text(
        manifest.read_text().replace("probe-runtime==1.0.0", "probe-runtime==2.0.0")
    )
    result = python_mirror.install("--no-dev", "--no-offline-export")
    assert result.returncode != 0
    assert not (python_mirror.repo / ".venv").exists()
    assert (python_mirror.repo / "uv.lock").read_bytes() == python_mirror.lock
