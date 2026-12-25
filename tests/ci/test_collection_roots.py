"""Where pytest looks for tests: the top-level `tests/` and every package's own `tests/`.

A test lives in a `tests/` directory, either the top-level one (e2e, contract and
shared-support tests) or `<pkg>/**/tests/` beside the code it proves. Bare `pytest`
and CI's backend shards (which pass no positional path) collect `testpaths` from
pyproject.toml, expanded as recursive globs. A tests directory that no glob
reaches is never collected and pytest says nothing, so completeness is asserted
here rather than trusted.

Being under a root is necessary, not sufficient: pytest also needs the file name
to match `python_files` (a `*_test.py` beside its peers is skipped silently) and
must be willing to recurse into every directory on the way (`build/`, `dist/`,
`venv/`, dot-directories). `_collection_problems` applies pytest's own rules to
every tracked module under a `tests/` directory, in both directions: a test module
that would not be collected, and a non-test module that would be.
"""

from __future__ import annotations

import fnmatch
import glob
import subprocess
import tomllib
from pathlib import Path

from base.host.boundary.json_values import is_object_dict, is_object_list
from base.host.boundary.untyped import object_of

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _str_list(value: object) -> list[str]:
    assert is_object_list(value)
    assert all(isinstance(item, str) for item in value)
    return [item for item in value if isinstance(item, str)]


def _pytest_options() -> tuple[list[str], list[str], list[str]]:
    pyproject = object_of(
        tomllib.loads, (_REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    )
    assert is_object_dict(pyproject)
    tool = pyproject["tool"]
    assert is_object_dict(tool)
    pytest_cfg = tool["pytest"]
    assert is_object_dict(pytest_cfg)
    ini = pytest_cfg["ini_options"]
    assert is_object_dict(ini)
    return _str_list(ini["testpaths"]), _str_list(ini["python_files"]), _str_list(ini["addopts"])


_TESTPATHS, _PYTHON_FILES, _ADDOPTS = _pytest_options()


def _tracked(pattern: str) -> list[str]:
    result = subprocess.run(  # noqa: S603 — fixed git query
        ["git", "-C", str(_REPO_ROOT), "ls-files", "-z", "--", pattern],
        capture_output=True,
        text=True,
        check=True,
    )
    return [path for path in result.stdout.split("\0") if path]


def _resolved_roots(root_dir: Path = _REPO_ROOT) -> list[str]:
    """The directories pytest visits for a bare invocation, expanded as it expands them."""
    roots: list[str] = []
    for pattern in _TESTPATHS:
        # pytest expands `testpaths` with glob.iglob itself; mirror it exactly.
        roots.extend(sorted(glob.iglob(pattern, root_dir=root_dir, recursive=True)))  # noqa: PTH207
    return roots


# pytest's default `norecursedirs` (pyproject.toml does not override it).
_NORECURSEDIRS = ("*.egg", ".*", "_darcs", "build", "CVS", "dist", "node_modules", "venv", "{arch}")
# A module under a `tests/` directory that carries a test-like name, was looked at by a
# person, and is not a test (name -> why). Empty: nothing is decided yet.
_DECIDED_NOT_TESTS: dict[str, str] = {}


def _fnmatch_ex(pattern: str, rel_path: str) -> bool:
    """pytest's `_pytest.pathlib.fnmatch_ex` for a POSIX path below a synthetic root.

    A pattern without `/` matches the last path component; one with `/` matches the
    whole absolute path, with `*/` prepended, and `*` also matches `/`. So
    `*/tests/*/test_*.py` reaches a file at any depth below `tests/`, and would also
    reach `tests/a/test_dir/helper.py`. The absolute path is synthetic so the verdict
    does not depend on where the checkout lives.
    """
    absolute = f"/repo/{rel_path}"
    if "/" not in pattern:
        return fnmatch.fnmatch(absolute.rsplit("/", 1)[-1], pattern)
    return fnmatch.fnmatch(absolute, f"*/{pattern}")


def _why_not_collected(
    rel_path: str,
    *,
    roots: list[str],
    python_files: list[str],
    norecursedirs: tuple[str, ...] = _NORECURSEDIRS,
) -> str | None:
    """Why a bare `pytest` never collects `rel_path`, or None when it does."""
    root = next((root for root in roots if rel_path.startswith(f"{root}/")), None)
    if root is None:
        return "it is outside every `testpaths` root"
    if not any(_fnmatch_ex(pattern, rel_path) for pattern in python_files):
        return f"it matches none of `python_files` {python_files}"
    # The root itself is explicit; pytest applies `norecursedirs` to what it recurses into.
    for directory in rel_path[len(root) + 1 :].split("/")[:-1]:
        if any(_fnmatch_ex(pattern, directory) for pattern in norecursedirs):
            return f"pytest never recurses into `{directory}/` (`norecursedirs`)"
    return None


def _collection_problems(
    tracked: list[str], *, roots: list[str], python_files: list[str]
) -> list[str]:
    """Every tracked module under a `tests/` directory that pytest treats unlike its name."""
    problems: list[str] = []
    for rel_path in tracked:
        *directories, name = rel_path.split("/")
        if "tests" not in directories:
            continue
        why_not = _why_not_collected(rel_path, roots=roots, python_files=python_files)
        if name.startswith("test_"):
            if why_not:
                problems.append(
                    f"{rel_path}: never collected, {why_not}. Fix the glob or move/rename the file."
                )
        elif why_not is None:
            problems.append(
                f"{rel_path}: collected as a test module although its name does not start "
                "with `test_` (a helper inside a `test_*` directory). Rename the directory."
            )
        elif (
            name.endswith("_test.py") or name.startswith("test")
        ) and rel_path not in _DECIDED_NOT_TESTS:
            problems.append(
                f"{rel_path}: named like a test but never collected. Rename it `test_*.py`, or "
                "rename the helper away from test names (or record the decision in "
                "`_DECIDED_NOT_TESTS`)."
            )
    return problems


def test_every_tracked_module_under_a_tests_directory_is_collected_as_its_name_says() -> None:
    """The completeness check: a test that is never collected keeps CI green while proving nothing."""
    tracked = _tracked("*.py")
    assert any("tests" in path.split("/")[:-1] for path in tracked), "discovery is broken"
    problems = _collection_problems(tracked, roots=_resolved_roots(), python_files=_PYTHON_FILES)
    assert not problems, "\n".join(problems)


def test_the_completeness_check_reports_each_way_a_module_escapes_collection() -> None:
    roots = ["tests", "base/pkg/tests"]
    python_files = _PYTHON_FILES
    tracked = [
        # fine: four levels deep, a conftest, a plain helper
        "tests/a/b/c/d/test_ok.py",
        "base/pkg/tests/conftest.py",
        "base/pkg/tests/helpers.py",
        # escapes: name, directory, root
        "base/pkg/tests/e_test.py",
        "base/pkg/tests/testing.py",
        "tests/build/test_in_build.py",
        "base/other/tests/test_no_root.py",
        # collected although it is not named like a test
        "tests/a/test_dir/helper.py",
    ]
    problems = _collection_problems(tracked, roots=roots, python_files=python_files)
    assert [problem.split(":")[0] for problem in problems] == [
        "base/pkg/tests/e_test.py",
        "base/pkg/tests/testing.py",
        "tests/build/test_in_build.py",
        "base/other/tests/test_no_root.py",
        "tests/a/test_dir/helper.py",
    ]
    assert "outside every `testpaths` root" in problems[3]
    assert "norecursedirs" in problems[2]


def test_no_pytest_option_or_conftest_excludes_tracked_tests_from_collection() -> None:
    addopts = _ADDOPTS
    assert not [arg for arg in addopts if arg.startswith(("--ignore", "--deselect"))], addopts
    excluders = sorted(
        path
        for path in _tracked("*conftest.py")
        if Path(path).name == "conftest.py"
        and any(
            name in (_REPO_ROOT / path).read_text(encoding="utf-8")
            for name in ("collect_ignore", "pytest_ignore_collect")
        )
    )
    assert excluders == [], (
        "a conftest excludes tests from collection: state why in this test's known list"
    )
