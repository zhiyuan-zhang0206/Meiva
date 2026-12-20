"""Structure budgets, shrink-only baseline, and the existing AST-rule scope."""

from __future__ import annotations

import ast
import json
import pathlib
import subprocess
from typing import Any, cast
from unittest.mock import Mock

import pytest
from radon.complexity import ComplexityVisitor

from base.host.proc import run_bounded
from scripts.lint import code_structure as lcs
from scripts.structure import baseline_shards
from scripts.structure.budgets import quality_budget as quality


def _write(root: pathlib.Path, name: str, n_lines: int) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("x = 1\n" * n_lines, encoding="utf-8")
    return path


def _clear_baseline_dir(root: pathlib.Path) -> pathlib.Path:
    """The shard directory, emptied of any shard files already there (created if
    absent) and carrying its README.md — read_worktree() requires the directory
    to exist, and the README is what keeps git tracking it even with zero shards."""
    directory = root / baseline_shards.SHARD_DIR
    if directory.is_dir():
        for path in directory.rglob("*.json"):
            path.unlink()
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "README.md").write_text("Structure baseline shards.\n", encoding="utf-8")
    return directory


def _baseline(
    root: pathlib.Path,
    *,
    files: dict[str, int] | None = None,
    directories: dict[str, int] | None = None,
    complexity: dict[str, int] | None = None,
    nesting: dict[str, int] | None = None,
    ambient_state: dict[str, int] | None = None,
) -> pathlib.Path:
    """Write the baseline as shards under scripts/structure/baseline/."""
    directory = _clear_baseline_dir(root)
    data = {
        "directories": directories or {},
        "files": files or {},
        "complexity": complexity or {},
        "nesting": nesting or {},
        "ambient_state": ambient_state or {},
        **{kind: {} for kind in ("private_imports", "owner_bypasses", "path_imports")},
    }
    for name, shard in baseline_shards.split(data).items():
        # String concat, not `/`: a test-only key can produce a shard name
        # starting with "/", which `directory / name` would treat as absolute.
        pathlib.Path(f"{directory}/{name}.json").parent.mkdir(parents=True, exist_ok=True)
        (pathlib.Path(f"{directory}/{name}.json")).write_text(
            baseline_shards.render(shard), encoding="utf-8"
        )
    return directory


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
    _baseline(tmp_path)
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "add", baseline_shards.SHARD_DIR)
    _git(tmp_path, "commit", "--quiet", "-m", "Empty baseline")


@pytest.mark.parametrize("lines", [600, 601, 700, 999, 1000, 1001])
@pytest.mark.parametrize("scope", ["base", "tests", "scripts"])
def test_line_budget_boundary(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scope: str, lines: int
) -> None:
    _write(tmp_path, f"{scope}/example.py", lines)

    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == (
        1 if lines > 1000 else 0
    )

    output = capsys.readouterr().out
    if lines > 1000:
        assert f"{scope}/example.py:{lines}:" in output
        assert "cohesive subpackage" in output
        assert "hard ceiling" in output
    else:
        assert output == ""


def test_directory_cap_counts_py_pyi_and_subdirectories(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _entries(tmp_path, "tests/package", 16)
    _write(directory, "types.pyi", 1)
    _write(directory / "child", "module.py", 1)
    _write(directory, "README.md", 1)
    _write(directory, "config.json", 1)
    _git(tmp_path, "add", "tests/package")
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    assert (
        "| directory-entries | tests/package | 20 | 20 | 0 | **yes** |" in capsys.readouterr().out
    )

    _write(directory, "extra.pyi", 1)
    _git(tmp_path, "add", "tests/package/extra.pyi")
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "tests/package: directory has 21 direct entries" in output
    assert "directory depth is unrestricted" in output


def test_directory_budgets_are_recursive_and_independent(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parent = _entries(tmp_path, "tests/package", 19)
    child = _entries(parent, "child", 20)
    _git(tmp_path, "add", "tests/package")
    assert (
        lcs.main([str(parent)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    )
    output = capsys.readouterr().out
    assert "| directory-entries | tests/package | 20 | 20 | 0 | **yes** |" in output
    assert "| directory-entries | tests/package/child | 20 | 20 | 0 | **yes** |" in output

    _write(child, "extra.py", 1)
    _git(tmp_path, "add", "tests/package/child/extra.py")
    assert (
        lcs.main([str(parent)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    )
    output = capsys.readouterr().out
    assert "tests/package/child: directory has 21 direct entries" in output
    assert "tests/package: directory" not in output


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

    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("name", [".hidden", "__pycache__", "migrations"])
@pytest.mark.parametrize("target_file", [False, True])
def test_explicit_hidden_cache_migrations_targets_check_directory_but_not_file_size(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], name: str, target_file: bool
) -> None:
    directory = _entries(tmp_path, f"tests/{name}", 21)
    path = _write(directory, "oversized.py", 1001)
    _git(tmp_path, "add", "-f", "--", str(directory))
    assert (
        lcs.main(
            [str(path if target_file else directory)],
            repo_root=tmp_path,
            baseline_base="HEAD",
            parse_ast=ast.parse,
        )
        == 1
    )
    output = capsys.readouterr().out
    assert f"tests/{name}: directory has 22 direct entries" in output
    assert "file is 1001 lines" not in output


@pytest.mark.parametrize("scope", ["docs", "ui"])
def test_docs_and_frontend_check_directories_without_widening_python_rules(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    directory = _entries(tmp_path, scope, 21)
    _write(directory, "oversized.py", 1001)
    _git(tmp_path, "add", scope)
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert f"{scope}: directory has 22 direct entries" in output
    assert "file is 1001 lines" not in output


def test_comparison_revision_without_baseline_directory_fails_the_guard(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "rm", "-r", baseline_shards.SHARD_DIR)
    _write(tmp_path, "README.md", 1)
    _git(tmp_path, "add", "README.md")
    _git(tmp_path, "commit", "--quiet", "-m", "No baseline directory")
    _write(tmp_path, "tests/oversized.py", 1001)
    _baseline(tmp_path)

    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "hard ceiling" in output
    assert f"{baseline_shards.SHARD_DIR}: baseline directory missing at" in output


def test_non_git_checkout_fails_the_guard(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / ".git").rename(tmp_path / "saved-git")
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert "cannot resolve" in capsys.readouterr().out


def test_missing_default_base_fails_instead_of_using_head(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert lcs.main([], repo_root=tmp_path, use_env_base=False, parse_ast=ast.parse) == 1
    captured = capsys.readouterr()
    assert "origin/main" in captured.out
    assert "falling back" not in captured.err
    assert "guard skipped" not in captured.err


def test_explicit_base_compares_the_selected_commit_instead_of_its_merge_base(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _git(tmp_path, "checkout", "--quiet", "-b", "comparison")
    _baseline(tmp_path, ambient_state={"base/q.py::import-time-call:atexit.register": 1})
    _commit_baseline(tmp_path)
    _git(tmp_path, "checkout", "--quiet", "-")
    _write_ambient_callbacks(tmp_path, "base/q.py", 1)
    _baseline(tmp_path, ambient_state={"base/q.py::import-time-call:atexit.register": 1})
    assert lcs.main([], repo_root=tmp_path, baseline_base="comparison", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert "added ambient_state entry" in capsys.readouterr().out


def test_explicit_fetched_base_works_without_ancestry_in_a_shallow_checkout(
    tmp_path: pathlib.Path,
) -> None:
    base = run_bounded(
        ["git", "-C", str(tmp_path), "rev-parse", "HEAD"],
        timeout=30,
        capture_output=True,
        text=True,
    ).stdout.strip()
    _write(tmp_path, "README.md", 1)
    _git(tmp_path, "add", "README.md")
    _git(tmp_path, "commit", "--quiet", "-m", "Change after the comparison revision")
    shallow = tmp_path.parent / "shallow"
    _git(tmp_path, "clone", "--quiet", "--depth", "1", tmp_path.as_uri(), str(shallow))
    _git(shallow, "fetch", "--quiet", "--depth", "1", "origin", base)
    ancestry = run_bounded(
        ["git", "-C", str(shallow), "merge-base", "HEAD", base],
        timeout=30,
        capture_output=True,
        text=True,
    )
    assert ancestry.returncode != 0
    assert lcs.main([], repo_root=shallow, baseline_base=base, parse_ast=ast.parse) == 0


# Malformed/misfiled/missing baseline shards: test_baseline_shard_validity_gate.py.


@pytest.mark.parametrize("ref", ["", "missing-base", "--octopus"])
def test_explicit_input_base_is_validated_instead_of_using_the_environment(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], ref: str
) -> None:
    assert lcs.main([], repo_root=tmp_path, baseline_base=ref, parse_ast=ast.parse) == 1
    assert f"baseline_base={ref!r} cannot resolve" in capsys.readouterr().out


def test_explicit_roots_do_not_share_checkout_state(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    other = tmp_path / "other-checkout"
    other.mkdir()
    _baseline(other)
    _git(other, "init", "--quiet")
    _git(other, "add", "-A")
    _git(other, "commit", "--quiet", "-m", "Other checkout")
    _write(tmp_path, "tests/big.py", 1001)
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert "tests/big.py:1001:" in capsys.readouterr().out
    assert lcs.main([], repo_root=other, baseline_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert "tests/big.py:1001:" in capsys.readouterr().out


def test_directory_with_unreadable_member_is_skipped(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    package = _entries(tmp_path, "base", 1)
    (package / "bad_utf8.py").write_bytes(b"\xff\xfe\x00bad")
    (package / "dangling.py").symlink_to(package / "missing.py")
    assert (
        lcs.main(
            [str(package / "bad_utf8.py")],
            repo_root=tmp_path,
            baseline_base="HEAD",
            parse_ast=ast.parse,
        )
        == 0
    )
    assert (
        lcs.main([str(package)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    )
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    _write(package, "big.py", 1001)
    assert (
        lcs.main([str(package)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    )
    assert "hard ceiling" in capsys.readouterr().out


def test_explicit_missing_target_is_an_error(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _write(tmp_path, "tests/ok.py", 1)
    missing = tmp_path / "typo.py"
    for args in ([str(missing)], [str(good), str(missing)]):
        assert lcs.main(args, repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
        assert f"error: target path(s) not found: {missing}" in capsys.readouterr().err


@pytest.mark.parametrize("target_is_directory", [False, True])
def test_explicit_docs_target_checks_directories_and_baseline_guard(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], target_is_directory: bool
) -> None:
    _baseline(tmp_path)
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "add", baseline_shards.SHARD_DIR)
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Freeze baseline")
    directory = _entries(tmp_path, "docs", 21)
    path = _write(directory, "oversized.py", 1001)
    args = [str(directory if target_is_directory else path)]
    _git(tmp_path, "add", "docs")
    assert lcs.main(args, repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    captured = capsys.readouterr()
    assert "docs: directory has 22 direct entries" in captured.out
    assert "file is 1001 lines" not in captured.out

    _baseline(tmp_path, files={"tests/unrelated.py": 1001})
    assert lcs.main(args, repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert "unknown section 'files'" in capsys.readouterr().err


def test_explicit_file_checks_parent_count_without_scanning_siblings(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    directory = _entries(tmp_path, "tests/package", 19)
    target = _write(directory, "selected.py", 1)
    _write(directory, "entry_0.py", 1001)
    _git(tmp_path, "add", "tests/package")
    assert (
        lcs.main([str(target)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    )
    assert (
        "| directory-entries | tests/package | 20 | 20 | 0 | **yes** |" in capsys.readouterr().out
    )

    _write(directory, "extra.py", 1)
    _git(tmp_path, "add", "tests/package/extra.py")
    assert (
        lcs.main([str(target)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    )
    output = capsys.readouterr().out
    assert "tests/package: directory has 21 direct entries" in output
    assert "entry_0.py" not in output


def test_explicit_directory_checks_itself_and_descendants_only(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    selected = _entries(tmp_path, "tests/selected", 20)
    _entries(tmp_path, "tests/unrelated", 21)
    _write(tmp_path, "tests/unrelated/oversized.py", 1001)
    _write(selected, "nested/oversized.py", 1001)
    _git(tmp_path, "add", "tests/selected", "tests/unrelated")

    assert (
        lcs.main([str(selected)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse)
        == 1
    )
    output = capsys.readouterr().out
    assert "tests/selected: directory has 21 direct entries" in output
    assert "tests/selected/nested/oversized.py:1001:" in output
    assert "unrelated" not in output


def test_explicit_repository_root_reaches_budget_scope(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(tmp_path, "scripts/oversized.py", 1001)
    assert (
        lcs.main([str(tmp_path)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse)
        == 1
    )
    assert "scripts/oversized.py:1001:" in capsys.readouterr().out


@pytest.mark.parametrize(
    "scope",
    [
        "meiva_harness",
        "meiva",
        "meiva_builtins",
        "base",
        "meiva_meta_harness",
        "tests",
        "scripts",
    ],
)
def test_ast_rules_apply_to_application_and_tooling_roles(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], scope: str
) -> None:
    path = _write(tmp_path, f"{scope}/example.py", 0)
    path.write_text(
        "from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import example\nmachine_role()\n",
        encoding="utf-8",
    )
    role = _write(tmp_path, "meizel.toml", 0)
    role.write_text(f'[roles]\napplication = ["{scope}"]\n', encoding="utf-8")
    _write(tmp_path, f"{scope}/__init__.py", 0)
    _git(tmp_path, "add", "meizel.toml", f"{scope}/__init__.py")

    governed = scope not in {"tests", "scripts"}
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert f"{scope}/example.py:2:" in output
    assert "`if TYPE_CHECKING:` is banned" in output
    assert "this is an application, not a library" in output
    assert "docs/conventions/python-conventions.md" in output
    if governed:
        assert f"{scope}/example.py:4:" in output
        assert "machine_role() is retired" in output
    else:
        assert "machine_role() is retired" not in output


def test_retired_role_reader_has_no_former_file_allowance(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The existing TYPE_CHECKING policy is independent of machine retirement.
    path = _source(
        tmp_path,
        "import typing\nif typing.TYPE_CHECKING:\n    import example\n",
        "meiva_harness/agent/graph/__init__.py",
    )
    manifest = _write(tmp_path, "meizel.toml", 0)
    manifest.write_text(
        '[roles]\napplication = ["meiva_harness", "meiva_meta_harness"]\n', encoding="utf-8"
    )
    policy = _write(tmp_path, "meizel.policy.toml", 0)
    policy.write_text(
        '[type-checking.files]\n"meiva_harness/agent/graph/__init__.py" = "Local lazy door"\n',
        encoding="utf-8",
    )
    _write(tmp_path, "meiva_harness/agent/__init__.py", 0)
    _write(tmp_path, "meiva_meta_harness/cli/__init__.py", 0)
    _git(
        tmp_path,
        "add",
        "meizel.toml",
        "meizel.policy.toml",
        "meiva_harness/agent/__init__.py",
        "meiva_meta_harness/cli/__init__.py",
    )
    role = _source(
        tmp_path,
        "def ask():\n    machine_role()\n",
        "meiva_meta_harness/cli/commands/lifecycle/start.py",
    )
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert (
        "meiva_meta_harness/cli/commands/lifecycle/start.py:2: machine_role() is retired"
        in capsys.readouterr().out
    )
    role.write_text("def ask(machine):\n    return machine.role()\n", encoding="utf-8")
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""
    path.write_text("value = 1\n", encoding="utf-8")


@pytest.mark.parametrize("destination_scope", ["base", "docs"])
def test_explicit_alias_preserves_resolved_ast_scope(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], destination_scope: str
) -> None:
    destination = _write(tmp_path, f"{destination_scope}/original.py", 1001)
    manifest = _write(tmp_path, "meizel.toml", 0)
    manifest.write_text('[roles]\napplication = ["base"]\n', encoding="utf-8")
    _write(tmp_path, "base/__init__.py", 0)
    _git(tmp_path, "add", "meizel.toml", "base/__init__.py")
    with destination.open("a", encoding="utf-8") as stream:
        stream.write("from typing import TYPE_CHECKING\nif TYPE_CHECKING:\n    import example\n")
    alias_scope = "docs" if destination_scope == "base" else "base"
    alias = tmp_path / alias_scope / "alias.py"
    alias.parent.mkdir(parents=True, exist_ok=True)
    alias.symlink_to(destination)

    assert lcs.main(
        [str(alias)], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse
    ) == (1 if destination_scope == "base" else 0)
    output = capsys.readouterr().out
    assert "hard ceiling" not in output
    if destination_scope == "base":
        assert "base/original.py:1003:" in output
        assert "TYPE_CHECKING" in output
    else:
        assert output == ""


def _source(root: pathlib.Path, source: str, name: str = "tests/q.py") -> pathlib.Path:
    path = _write(root, name, 0)
    path.write_text(source, encoding="utf-8")
    return path


def _branches(cc: int) -> str:
    return "def f(x):\n" + "    if x: pass\n" * (cc - 1) + "    return x\n"


def _nested(depth: int) -> str:
    body = "".join("    " * i + "if x:\n" for i in range(1, depth + 1))
    return f"def f(x):\n{body}{'    ' * (depth + 1)}pass\n"


def _commit_baseline(root: pathlib.Path) -> None:
    _git(root, "add", baseline_shards.SHARD_DIR)
    _git(root, "commit", "--quiet", "--allow-empty", "-m", "Baseline snapshot")


@pytest.mark.parametrize(
    "kind,value,rc",
    [("complexity", 15, 1), ("complexity", 14, 0), ("nesting", 5, 0), ("nesting", 6, 1)],
)
def test_quality_boundaries(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str, value: int, rc: int
) -> None:
    _source(tmp_path, _branches(value) if kind == "complexity" else _nested(value))
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == rc
    captured = capsys.readouterr()
    assert (f"tests/q.py::f: {kind} {value}" in captured.out) == bool(rc)
    assert "complexity warnings" not in captured.err


def test_function_qualnames_duplicates_and_lambda_exclusion() -> None:
    tree = ast.parse(
        "class Outer:\n    class Inner:\n        def method(self): pass\ndef p():\n    def c(): pass\n    def c(): pass\n    return lambda: 1\nasync def p(): pass\n"
        "try:\n    pass\nexcept Exception:\n    def recovered(): pass\n"
        "match value:\n    case 1:\n        def matched(): pass\n"
    )
    measured = quality.measure_quality(
        tree, "tests/q.py", visitor_from_ast=cast(Any, ComplexityVisitor).from_ast
    )
    expected = {
        "tests/q.py::Outer.Inner.method",
        "tests/q.py::p",
        "tests/q.py::p.<locals>.c",
        "tests/q.py::p.<locals>.c#2",
        "tests/q.py::p#2",
        "tests/q.py::recovered",
        "tests/q.py::matched",
    }
    assert set(measured["complexity"]) == set(measured["nesting"]) == expected
    assert set(measured["complexity"].values()) == {1}


def test_function_local_class_method_and_closure_are_measured() -> None:
    tree = ast.parse(
        "def outer():\n    class Local:\n        def method(self):\n            def closure(x):\n                if x: return 1\n            return closure\n"
    )
    assert quality.measure_quality(
        tree, "tests/q.py", visitor_from_ast=cast(Any, ComplexityVisitor).from_ast
    ) == {
        "complexity": {
            "tests/q.py::outer": 1,
            "tests/q.py::outer.<locals>.Local.method": 1,
            "tests/q.py::outer.<locals>.Local.method.<locals>.closure": 2,
        },
        "nesting": {
            "tests/q.py::outer": 0,
            "tests/q.py::outer.<locals>.Local.method": 0,
            "tests/q.py::outer.<locals>.Local.method.<locals>.closure": 1,
        },
    }


@pytest.mark.parametrize(
    "body,depth",
    [
        ("if x:\n    pass\nelif y:\n    pass\nelif z:\n    pass\n", 1),
        ("if x:\n    pass\nelse:\n    if y: pass\n", 2),
        ("try:\n    pass\nexcept Exception:\n    pass\nelse:\n    pass\nfinally:\n    pass\n", 1),
        ("try:\n    pass\nexcept Exception:\n    if x: pass\n", 2),
        ("try:\n    pass\nexcept Exception:\n    pass\nelse:\n    if x: pass\n", 2),
        ("try:\n    pass\nfinally:\n    if x: pass\n", 2),
        ("with a, b:\n    value = [x for x in xs if x]\n    fn = lambda: 1 if x else 0\n", 1),
        (
            "async with a, b:\n    async for x in xs:\n        while x:\n            for y in ys: pass\n",
            4,
        ),
        ("match x:\n    case 1:\n        if y: pass\n", 2),
        (
            "@decorate([x for x in xs if x])\ndef nested():\n    if x:\n        if y: pass\nclass Local:\n    if x:\n        if y: pass\n",
            0,
        ),
    ],
)
def test_nesting_semantics(body: str, depth: int) -> None:
    assert quality.max_depth(ast.parse(body).body) == depth


@pytest.mark.parametrize("directory", [False, True])
def test_explicit_quality_targets_restrict_hard_violations(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], directory: bool
) -> None:
    selected = _source(tmp_path, _branches(14), "tests/chosen/a.py")
    _source(tmp_path, _branches(15), "tests/other/hard.py")
    args = [str(selected.parent if directory else selected)]
    assert lcs.main(args, repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    captured = capsys.readouterr()
    assert "tests/other/hard.py::f" in captured.out
    assert "complexity warnings" not in captured.err


def _write_ambient_callbacks(root: pathlib.Path, path: str, count: int) -> None:
    source = root / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("import atexit\n" + "atexit.register(lambda: None)\n" * count)


@pytest.mark.parametrize(
    "kind,key,value",
    [
        ("ambient_state", "base/q.py::import-time-call:atexit.register", 2),
    ],
)
@pytest.mark.parametrize("delta", [-1, 1])
@pytest.mark.parametrize("base", ["explicit", "origin"])
def test_committed_baseline_change_uses_base_revision(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
    key: str,
    value: int,
    delta: int,
    base: str,
) -> None:
    _write_ambient_callbacks(tmp_path, "base/q.py", value)
    _baseline(tmp_path, **{kind: {key: value}})
    _git(tmp_path, "init", "--quiet")
    _commit_baseline(tmp_path)
    _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    _write_ambient_callbacks(tmp_path, "base/q.py", value + delta)
    _baseline(tmp_path, **{kind: {key: value + delta}})
    _commit_baseline(tmp_path)
    if base == "explicit":
        _git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
        rc = lcs.main([], repo_root=tmp_path, env_base="HEAD~1", parse_ast=ast.parse)
    else:
        rc = lcs.main([], repo_root=tmp_path, use_env_base=False, parse_ast=ast.parse)
    assert rc == (1 if delta > 0 else 0)
    captured = capsys.readouterr()
    assert (f"raised {kind} entry {key}" in captured.out) == (delta > 0)
    assert "guard skipped" not in captured.err


@pytest.mark.parametrize("ref", ["missing-structure-base", "--octopus", "--independent", ""])
def test_explicit_unresolvable_base_fails(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    ref: str,
) -> None:
    _git(tmp_path, "init", "--quiet")
    _commit_baseline(tmp_path)
    assert lcs.main([], repo_root=tmp_path, env_base=ref, parse_ast=ast.parse) == 1
    assert f"LINT_STRUCTURE_BASELINE_BASE={ref!r} cannot resolve" in capsys.readouterr().out


@pytest.mark.parametrize("previous,rc", [("valid", 0), ("raised", 1), ("malformed", 1)])
def test_guard_rejects_an_invalid_base_baseline(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], previous: str, rc: int
) -> None:
    # A malformed base shard: "invalid base baseline", not "invalid baseline".
    if previous == "malformed":
        directory = _clear_baseline_dir(tmp_path)
        (directory / "tests.json").write_text("not JSON", encoding="utf-8")
    else:
        _baseline(tmp_path, ambient_state={"base/q.py::import-time-call:atexit.register": 2})
    _git(tmp_path, "init", "--quiet")
    _commit_baseline(tmp_path)
    count = 3 if previous == "raised" else 2
    _write_ambient_callbacks(tmp_path, "base/q.py", count)
    _baseline(tmp_path, ambient_state={"base/q.py::import-time-call:atexit.register": count})

    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == rc
    captured = capsys.readouterr()
    if previous == "malformed":
        assert "invalid base baseline" in captured.out
    elif previous == "raised":
        assert (
            "raised ambient_state entry base/q.py::import-time-call:atexit.register" in captured.out
        )
    else:
        assert captured.out == ""


def test_ast_and_radon_share_one_parse(
    tmp_path: pathlib.Path,
) -> None:
    _source(tmp_path, _branches(2), "base/q.py")
    parse = Mock(wraps=ast.parse)
    visitor = Mock(wraps=cast(Any, ComplexityVisitor).from_ast)

    def _measure(tree: ast.AST, rel: str) -> dict[str, dict[str, int]]:
        return quality.measure_quality(tree, rel, visitor_from_ast=visitor)

    measure = Mock(wraps=_measure)
    assert (
        lcs.main(
            [],
            repo_root=tmp_path,
            baseline_base="HEAD",
            parse_ast=parse,
            measure_quality=measure,
        )
        == 0
    )
    assert parse.call_count == 1
    assert visitor.call_count == 1
    assert visitor.call_args.args[0] is measure.call_args.args[0]


@pytest.mark.parametrize("kind", ["files", "directories", "complexity", "nesting"])
@pytest.mark.parametrize("entries", [{}, {"tests/q.py::f": 999}])
def test_retired_budget_sections_cannot_be_reintroduced(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str, entries: dict[str, int]
) -> None:
    directory = _clear_baseline_dir(tmp_path)
    (directory / "tests.json").write_text(json.dumps({kind: entries}), encoding="utf-8")
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert f"unknown section '{kind}'" in capsys.readouterr().err


@pytest.mark.parametrize(
    "path", ["tools/helper.py", "jobs/helper.py", "tests/helpers.py", "conftest.py"]
)
def test_untracked_type_guard_uses_the_target_repository_scope(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str], path: str
) -> None:
    manifest = _write(tmp_path, "meizel.toml", 0)
    manifest.write_text(
        '[roles]\ntooling = ["tools"]\ntemplates = ["jobs"]\ntests = ["tests"]\n',
        encoding="utf-8",
    )
    for directory in ("tools", "jobs", "tests"):
        _write(tmp_path, f"{directory}/__init__.py", 0)
    _git(tmp_path, "add", "meizel.toml", "tools", "jobs", "tests")
    source = _write(tmp_path, path, 0)
    source.write_text(
        "from typing import TYPE_CHECKING as TC\nif TC:\n    import decimal\n", encoding="utf-8"
    )
    assert lcs.main([], repo_root=tmp_path, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert f"{path}:2: `if TYPE_CHECKING:` is banned" in capsys.readouterr().out
