"""`--only FILE...` — the changed-files mode the commit hooks run the standalone lints in.

A hook that scans the whole repository on every commit costs seconds that grow with the
repository; `--only` makes the cost grow with the change instead. That is only safe if
three things hold, and the lints below are held to all of them:

- a changed file gets the verdict a full scan would give it (same scope, same exemptions);
- a file that did not change is not judged, so the run really is proportional to the change;
- an edit to the lint tooling (or to an input its rule reads) widens the run to the full
  scan, because it can change the verdict of files that did not move.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import ModuleType

import pytest
from meizel.api import framework_dirs, lint_common, roles_at, source_tree

from scripts.content_lint import lint_no_tailnet
from scripts.lint.diagnostics import (
    time_bomb,
)

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FRAMEWORK_DIRS = framework_dirs(roles_at(_REPO_ROOT))

# A path every lint's tooling-edit check treats as "the lint itself changed".
_TOOLING = "scripts/lint/some_lint.py"


# ── the shared helpers ──────────────────────────────────────────────────────


def test_changed_scope(tmp_path: Path) -> None:
    for rel in (
        "base/a.py",
        "scripts/lint/x.py",
        "scripts/lint/tests/test_x.py",
        "base/host/env/c.py",
    ):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("x = 1\n")
    (tmp_path / "meizel.policy.toml").write_text(
        '[lint]\ntooling = ["scripts/content_lint/", "scripts/lint/", "scripts/rules/", "scripts/structure/"]\n'
    )
    tree = source_tree(tmp_path)
    assert lint_common.changed_scope(tree, None) is None
    assert lint_common.changed_scope(tree, ["base/a.py"]) == {"base/a.py"}
    assert lint_common.changed_scope(tree, []) == frozenset()
    # Tooling widens; the tooling's own tests do not.
    assert lint_common.changed_scope(tree, ["base/a.py", "scripts/lint/x.py"]) is None
    assert lint_common.changed_scope(tree, ["scripts/lint/tests/test_x.py"]) == {
        "scripts/lint/tests/test_x.py"
    }
    # A lint's own inputs widen too.
    assert (
        lint_common.changed_scope(tree, ["base/host/env/c.py"], inputs=("base/host/env/",)) is None
    )
    assert lint_common.changed_scope(tree, ["base/host/env/c.py"]) == {"base/host/env/c.py"}


def test_changed_scope_rejects_a_path_that_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"not found: typo\.py"):
        lint_common.changed_scope(source_tree(tmp_path), ["typo.py"])


# ── every lint: the same verdict for a changed file, none for an unchanged one ───


@dataclass
class Case:
    module: ModuleType
    bad_path: str
    bad_source: str
    clean_path: str = ""
    extra: dict[str, str] = field(default_factory=dict[str, str])
    needs_git: bool = False

    def clean(self) -> str:
        return self.clean_path or str(
            Path(self.bad_path).with_name("clean" + Path(self.bad_path).suffix)
        )


_TAILNET_IP = ".".join(["100", "64", "1", "2"])  # spelled in pieces: the lint scans this file too

CASES = [
    Case(
        time_bomb,
        "tests/test_a.py",
        "def test_x():\n    f(since='2026-09-06')\n",
    ),
    Case(
        lint_no_tailnet,
        "docs/a.md",
        f"see {_TAILNET_IP}\n",
        needs_git=True,
    ),
]


@pytest.fixture
def fake_repo(tmp_path: Path) -> Path:
    """A scratch repository, deliberately placed under directories named like the ones lints
    skip (`tmp`, `build`): pytest's own temp dir is `/tmp/...` on CI and `/var/folders/...` on a
    Mac, and a lint that judged the PATH of the checkout instead of the path below it passed on
    one and silently scanned nothing on the other."""
    root = tmp_path / "tmp" / "build" / "repo"
    for rel in (
        *_FRAMEWORK_DIRS,
        "scripts",
        "packaging",
        "tests",
        "base/lm",
    ):
        (root / rel).mkdir(parents=True, exist_ok=True)
    (root / "meizel.policy.toml").write_text(
        '[lint]\ntooling = ["scripts/content_lint/", "scripts/lint/", "scripts/rules/", "scripts/structure/"]\n',
        encoding="utf-8",
    )
    return root


def _write(root: Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8")


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.module.__name__.rsplit(".", 1)[-1])
def test_only_judges_exactly_the_changed_files(case: Case, fake_repo: Path) -> None:
    lint = case.module
    if case.needs_git:
        subprocess.run(["git", "init", "-q"], cwd=fake_repo, check=True)
    _write(fake_repo, case.bad_path, case.bad_source)
    _write(fake_repo, case.clean(), "x = 1\n")
    for rel, text in case.extra.items():
        _write(fake_repo, rel, text)
    _write(fake_repo, _TOOLING, "")
    if case.needs_git:
        subprocess.run(["git", "add", "--", "."], cwd=fake_repo, check=True)

    main: Callable[[list[str]], int] = partial(lint.main, repo_root=fake_repo)
    assert main([]) == 1, "the sample must be a violation the full scan reports"
    assert main(["--only", case.bad_path]) == 1, "a changed file gets the full scan's verdict"
    assert main(["--only", case.clean()]) == 0, "a file that did not change is not judged"
    assert main(["--only", case.clean(), _TOOLING]) == 1, "a tooling edit widens to the full scan"
    assert main(["--only"]) == 0, "nothing changed, nothing to judge"
