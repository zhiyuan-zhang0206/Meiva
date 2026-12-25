from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from scripts.rules.meizel_adapter import framework_dirs, roles_at

_REPO_ROOT = Path(__file__).resolve().parents[2]
_FRAMEWORK_DIRS = framework_dirs(roles_at(_REPO_ROOT))


def _write(root: Path, rel: str, body: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(body), encoding="utf-8")
    return path


def test_async_lint_exempts_a_package_tests_directory(
    tmp_path: Path,
) -> None:
    from scripts.lint import async_no_sync_blocking as lint

    body = "import time\n\nasync def handler() -> None:\n    time.sleep(1)\n"
    _write(tmp_path, "meiva_meta_harness/browser_http/agents/tests/test_handler.py", body)
    _write(tmp_path, "meiva_meta_harness/browser_http/tests/test_routes.py", body)
    (tmp_path / "base").mkdir()
    assert (
        lint.main(
            [],
            repo_root=tmp_path,
            definition_dirs=("base",),
            repo_blocking_helpers=set[str](),
        )
        == 0
    )

    _write(tmp_path, "meiva_meta_harness/browser_http/agents/handler.py", body)
    assert (
        lint.main(
            [],
            repo_root=tmp_path,
            definition_dirs=("base",),
            repo_blocking_helpers=set[str](),
        )
        == 1
    )


def test_fixture_scope_lint_default_scan_reaches_a_package_tests_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.lint import fixture_scope as lint

    _write(
        tmp_path,
        "pyproject.toml",
        '[tool.pytest.ini_options]\ntestpaths = ["tests", "base/**/tests", "meiva_meta_harness/**/tests", "meiva_harness/**/tests"]\n',
    )
    fixture = """
        import os

        import pytest


        @pytest.fixture(scope="session")
        def leaky() -> None:
            os.environ["MEIVA_X"] = "1"
    """
    _write(tmp_path, "tests/e2e/conftest.py", fixture)
    assert lint.main([], repo_root=tmp_path) == 1
    top_level = capsys.readouterr().out

    (tmp_path / "tests/e2e/conftest.py").unlink()
    _write(tmp_path, "meiva_harness/lm/tests/packages/conftest.py", fixture)
    assert lint.main([], repo_root=tmp_path) == 1
    in_package = capsys.readouterr().out
    assert in_package == top_level.replace("tests/e2e/", "meiva_harness/lm/tests/packages/")


def _time_bomb_root(root: Path) -> None:
    for name in (*_FRAMEWORK_DIRS, "scripts", "packaging", "tests"):
        (root / name).mkdir(exist_ok=True)


def test_time_bomb_lint_default_scan_reaches_a_package_tests_directory(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from scripts.lint.diagnostics import time_bomb as lint

    _time_bomb_root(tmp_path)
    _write(tmp_path, "tests/test_window.py", 'since = "2026-09-06"\n')
    assert lint.main([], repo_root=tmp_path) == 1
    assert "time-bomb fixture date" in capsys.readouterr().err

    (tmp_path / "tests/test_window.py").unlink()
    _write(tmp_path, "meiva/support/packages/tests/test_window.py", 'since = "2026-09-06"\n')
    assert lint.main([], repo_root=tmp_path) == 1
    assert "meiva/support/packages/tests/test_window.py" in capsys.readouterr().err
