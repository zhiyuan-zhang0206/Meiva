"""Structure budgets and the existing AST-rule scope."""

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs
from scripts.structure.budgets import quality_budget as quality


def _write(root: pathlib.Path, name: str, n_lines: int) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n" * n_lines, encoding="utf-8")
    return path


def _entries(root: pathlib.Path, name: str, count: int) -> pathlib.Path:
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    for index in range(count):
        _write(directory, f"entry_{index}.py", 1)
    return directory


def _git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(  # noqa: S603 — arguments are fixed test commands, never external input.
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


@pytest.fixture(autouse=True)
def _isolated_repo(tmp_path: pathlib.Path) -> None:
    """Every main() call scans and invokes Git only in its own temporary root."""
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Comparison commit")


@pytest.mark.parametrize(
    "lines",
    [
        1000,
        1001,
    ],
)
@pytest.mark.parametrize(
    "scope",
    [
        "base",
    ],
)
def test_line_budget_boundary(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scope: str, lines: int
) -> None:
    _write(tmp_path, f"{scope}/example.py", lines)

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == (
        1 if lines > 1000 else 0
    )

    output = capsys.readouterr().out
    if lines > 1000:
        assert f"{scope}/example.py:{lines}:" in output
        assert "cohesive subpackage" in output
        assert "hard ceiling" in output
    else:
        assert output == ""


def test_file_budgets_do_not_traverse_hidden_cache_migrations_or_links(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _entries(tmp_path, "tests/package", 20)
    _write(directory, ".hidden.py", 1001)
    for name in (".hidden", "__pycache__", "migrations"):
        excluded = _entries(directory, name, 21)
        _write(excluded, "oversized.py", 1001)
        _write(excluded, "nested/oversized.py", 1001)
    external = _entries(tmp_path, "docs/linked", 21)
    external_file = _write(external, "oversized.py", 1001)
    (directory / "linked.py").symlink_to(external_file)
    (directory / "linked_dir").symlink_to(external, target_is_directory=True)
    (directory / "dangling.py").symlink_to(directory / "missing.py")

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


def test_missing_default_base_fails_instead_of_using_head(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lcs.main([], repo_root=tmp_path, use_env_base=False, parse_ast=ast.parse) == 1
    captured = capsys.readouterr()
    assert "origin/main" in captured.out
    assert "falling back" not in captured.err
    assert "guard skipped" not in captured.err


def test_explicit_missing_target_is_an_error(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _write(tmp_path, "tests/ok.py", 1)
    missing = tmp_path / "typo.py"
    for args in ([str(missing)], [str(good), str(missing)]):
        assert lcs.main(args, repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 1
        assert f"error: target path(s) not found: {missing}" in capsys.readouterr().err


def test_explicit_directory_checks_itself_and_descendants_only(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    selected = _entries(tmp_path, "tests/selected", 20)
    _entries(tmp_path, "tests/unrelated", 21)
    _write(tmp_path, "tests/unrelated/oversized.py", 1001)
    _write(selected, "nested/oversized.py", 1001)
    _git(tmp_path, "add", "tests/selected", "tests/unrelated")

    assert (
        lcs.main([str(selected)], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse)
        == 1
    )
    output = capsys.readouterr().out
    assert "tests/selected: directory has 21 direct entries" in output
    assert "tests/selected/nested/oversized.py:1001:" in output
    assert "unrelated" not in output


@pytest.mark.parametrize(
    "scope",
    [
        "base",
    ],
)
def test_ast_rules_apply_to_application_and_tooling_roles(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    path = _write(tmp_path, f"{scope}/example.py", 0)
    path.write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import example\n",
        encoding="utf-8",
    )
    role = _write(tmp_path, "meizel.toml", 0)
    role.write_text(f'[roles]\napplication = ["{scope}"]\n', encoding="utf-8")
    _write(tmp_path, f"{scope}/__init__.py", 0)
    _git(tmp_path, "add", "meizel.toml", f"{scope}/__init__.py")

    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert f"{scope}/example.py:2:" in output
    assert "`if TYPE_CHECKING:` is banned" in output
    assert "this is an application, not a library" in output
    assert "docs/conventions/python-conventions.md" in output


def _source(root: pathlib.Path, source: str, name: str = "tests/q.py") -> pathlib.Path:
    path = _write(root, name, 0)
    path.write_text(source, encoding="utf-8")
    return path


def _branches(cc: int) -> str:
    return "def f(x):\n" + "    if x: pass\n" * (cc - 1) + "    return x\n"


def _nested(depth: int) -> str:
    body = "".join("    " * i + "if x:\n" for i in range(1, depth + 1))
    return f"def f(x):\n{body}{'    ' * (depth + 1)}pass\n"


@pytest.mark.parametrize(
    "kind,value,rc",
    [("complexity", 15, 1), ("complexity", 14, 0), ("nesting", 5, 0), ("nesting", 6, 1)],
)
def test_quality_boundaries(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str, value: int, rc: int
) -> None:
    _source(tmp_path, _branches(value) if kind == "complexity" else _nested(value))
    assert lcs.main([], repo_root=tmp_path, comparison_base="HEAD", parse_ast=ast.parse) == rc
    captured = capsys.readouterr()
    assert (f"tests/q.py::f: {kind} {value}" in captured.out) == bool(rc)
    assert "complexity warnings" not in captured.err


@pytest.mark.parametrize(
    "body,depth",
    [
        ("if x:\n    pass\nelif y:\n    pass\nelif z:\n    pass\n", 1),
        ("try:\n    pass\nexcept Exception:\n    if x: pass\n", 2),
        (
            "@decorate([x for x in xs if x])\ndef nested():\n    if x:\n        if y: pass\nclass Local:\n    if x:\n        if y: pass\n",
            0,
        ),
    ],
)
def test_nesting_semantics(body: str, depth: int) -> None:
    assert quality.max_depth(ast.parse(body).body) == depth


@pytest.mark.parametrize(
    "ref",
    [
        "missing-structure-base",
    ],
)
def test_explicit_unresolvable_base_fails(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    ref: str,
) -> None:
    assert lcs.main([], repo_root=tmp_path, env_base=ref, parse_ast=ast.parse) == 1
    assert f"LINT_STRUCTURE_BASELINE_BASE={ref!r} cannot resolve" in capsys.readouterr().out
