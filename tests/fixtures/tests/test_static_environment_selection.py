# meiva:note
# Exercises automatic static/native process ownership through real pytest collection and execution.

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.fixture
def owned_tree(tmp_path: Path) -> Path:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    # meiva:note
    # The native fixtures are the repository's to declare, as this repository's policy declares them.
    (tmp_path / "meizel.policy.toml").write_text(
        '[test-graph]\nnative-fixtures = ["db_url", "redis_url"]\n', encoding="utf-8"
    )
    (tmp_path / "conftest.py").write_text(
        "pytest_plugins = [\n"
        "    'tests.fixtures.env_bootstrap',\n"
        "    'tests.fixtures.static_environment',\n"
        "    'tests.fixtures.provisioning',\n"
        "]\n",
        encoding="utf-8",
    )
    for rel in (
        "tools/tests/test_tool.py",
        "tools/tests/nested/test_child.py",
        "canaries/test_boundary.py",
    ):
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        assertion = (
            "os.environ['STATIC_SCOPE_VALUE'] == 'retained'"
            if rel.startswith("tools/tests/")
            else "2 + 2 == 4"
        )
        path.write_text(
            f"import os\ndef test_contract():\n    assert {assertion}\n", encoding="utf-8"
        )
    native_db = tmp_path / "native/test_database.py"
    native_db.parent.mkdir(parents=True, exist_ok=True)
    native_db.write_text(
        "def test_contract(db_url):\n    assert db_url\n",
        encoding="utf-8",
    )
    native_neighbor = tmp_path / "tools/tests_backup/test_neighbor.py"
    native_neighbor.parent.mkdir(parents=True, exist_ok=True)
    native_neighbor.write_text(
        "def test_contract(redis_url):\n    assert redis_url\n",
        encoding="utf-8",
    )
    (tmp_path / "tools/tests/conftest.py").write_text(
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def retained_scope(monkeypatch):\n"
        "    monkeypatch.setenv('STATIC_SCOPE_VALUE', 'retained')\n",
        encoding="utf-8",
    )
    # `meizel tests --lane` (v0.14.0 Rust engine) lists tracked files via `git ls-files`.
    for git_args in (["git", "init", "-q"], ["git", "add", "-A"]):
        subprocess.run(git_args, cwd=tmp_path, check=True)  # noqa: S603 — fixed git argv
    return tmp_path


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env.pop("PYTEST_ADDOPTS", None)
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return subprocess.run(  # noqa: S603 — own interpreter, synthetic test-owned tree
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *args],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _collected(root: Path, *args: str) -> set[str]:
    result = _run(root, "--collect-only", *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return {line for line in result.stdout.splitlines() if "::" in line}


def test_static_and_native_ownership_partition_collection_and_keep_local_fixtures(
    owned_tree: Path,
) -> None:
    whole = _collected(owned_tree)
    static = _collected(owned_tree, "--test-environment=static")
    native = _collected(owned_tree, "--omit-static-tests")
    assert len(whole) == 5
    assert static == {
        "tools/tests/test_tool.py::test_contract",
        "tools/tests/nested/test_child.py::test_contract",
        "canaries/test_boundary.py::test_contract",
    }
    assert static.isdisjoint(native)
    assert whole == static | native
    result = _run(owned_tree, "--test-environment=static")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "3 passed" in result.stdout


def test_static_selection_refuses_an_escaping_path(owned_tree: Path) -> None:
    (owned_tree / "tools/tests/escape").symlink_to(owned_tree / "native", target_is_directory=True)
    result = _run(owned_tree, "--test-environment=static", "tools/tests/escape")
    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "Static processes accept only owned static test paths" in result.stderr
