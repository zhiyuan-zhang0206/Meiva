"""A package's own `tests/` directory under the structure gate.

Tests live either in the top-level `tests/` or beside the code they prove, in
`<pkg>/**/tests/`. Every rule that treats `tests/` specially must treat both
places alike, or the tests that move into a package silently change what the
gate does to them: strict budgets and the AST rules.
"""

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs
from scripts.rules.language import path_imports


@pytest.fixture(autouse=True)
def _isolated_repo(tmp_path: pathlib.Path) -> None:
    """Each main() call scans only its own temporary root."""
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Comparison commit")


def _module(path: pathlib.Path, body: str = "x = 1\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 — fixed test commands, never external input
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Structure gate test",
            "-c",
            "user.email=structure-test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    )


# ── AST rules ───────────────────────────────────────────────────────────────

_BREAKS_EVERY_AST_RULE = """\
import sys
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import decimal

sys.path.insert(0, "/somewhere")
"""


@pytest.mark.parametrize(
    "location",
    [
        "base/pkg/tests/test_x.py",
    ],
)
def test_ast_rules_do_not_govern_a_package_tests_directory(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], location: str
) -> None:
    pkg = location.split("/", 1)[0]
    _module(tmp_path / "meizel.toml", f'[roles]\napplication = ["{pkg}"]\n')
    _module(tmp_path / f"{pkg}/__init__.py", "")
    _git(tmp_path, "add", "meizel.toml", f"{pkg}/__init__.py")
    _module(tmp_path / location, _BREAKS_EVERY_AST_RULE)
    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "location",
    [
        "base/pkg/mod.py",
    ],
)
def test_the_same_source_outside_tests_is_governed(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], location: str
) -> None:
    """The control: the exemption is the location, not a weakened rule."""
    pkg = location.split("/", 1)[0]
    _module(tmp_path / "meizel.toml", f'[roles]\napplication = ["{pkg}"]\n')
    _module(tmp_path / f"{pkg}/__init__.py", "")
    _git(tmp_path, "add", "meizel.toml", f"{pkg}/__init__.py")
    _module(tmp_path / location, _BREAKS_EVERY_AST_RULE)
    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 1
    out = capsys.readouterr().out
    assert "`if TYPE_CHECKING:` is banned" in out


def test_path_import_rule_skips_test_files_at_any_depth() -> None:
    tree = ast.parse('import sys\nsys.path.insert(0, "/somewhere")\n')
    scopes = path_imports.Scopes(scope=("meiva_builtins/",), skills=("meiva_builtins/skills/",))
    assert (
        path_imports.measure(
            tree, "meiva_builtins/skills/integrations/gmail/scripts/tests/test_gmail.py", scopes
        )
        == {}
    )
    assert (
        path_imports.measure(
            tree, "meiva_builtins/tests/schedules/test_goal_watch_filter.py", scopes
        )
        == {}
    )
    assert path_imports.measure(
        tree, "meiva_builtins/skills/integrations/gmail/scripts/run.py", scopes
    ) == {"meiva_builtins/skills/integrations/gmail/scripts/run.py::sys.path": [2]}
