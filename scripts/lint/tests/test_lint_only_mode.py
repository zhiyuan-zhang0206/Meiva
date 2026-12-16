"""`--only FILE...` — the changed-files mode the commit hooks run the standalone lints in.

A hook that scans the whole repository on every commit costs seconds that grow with the
repository; `--only` makes the cost grow with the change instead. That is only safe if
three things hold, and each lint is held to all of them below:

- a changed file gets the verdict a full scan would give it (same scope, same exemptions);
- a file that did not change is not judged, so the run really is proportional to the change;
- an edit to the lint tooling (or to an input its rule reads) widens the run to the full
  scan, because it can change the verdict of files that did not move.
"""

from __future__ import annotations

import ast
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from types import ModuleType

import pytest
from meizel.api import framework_dirs, lint_common, roles_at, select_packages, source_tree

from base.host.proc import run_bounded
from scripts.content_lint import lint_no_cjk, lint_no_domain_owner, lint_no_tailnet
from scripts.lint import (
    async_no_sync_blocking,
    code_structure,
    fixture_scope,
    host_platform_marks,
    no_terminated_writes,
    pool_keepalives,
)
from scripts.lint.diagnostics import (
    hermetic_transactions,
    logger_add_diagnose,
    loguru_format,
    time_bomb,
)
from scripts.lint.plugins import no_plugin_wrap
from scripts.rules.language import no_script_sibling_imports
from scripts.rules.owners import clock_lattice, clock_lattice_cli
from scripts.rules.state import no_os_environ, turn_scoped_config

_REPO_ROOT = Path(__file__).resolve().parents[3]
_FRAMEWORK_DIRS = framework_dirs(roles_at(_REPO_ROOT))

# A path every lint's tooling-edit check treats as "the lint itself changed".
_TOOLING = "scripts/lint/some_lint.py"


# ── the shared helpers ──────────────────────────────────────────────────────


def test_split_only_takes_the_rest_of_argv() -> None:
    assert lint_common.split_only(["a", "--only", "b.py", "c.py"]) == (["a"], ["b.py", "c.py"])
    assert lint_common.split_only(["a"]) == (["a"], None)
    assert lint_common.split_only(["--only"]) == ([], [])  # nothing changed is an answer


def test_changed_scope(tmp_path: Path) -> None:
    for rel in (
        "base/a.py",
        "scripts/lint/x.py",
        "scripts/lint/tests/test_x.py",
        "base/config/c.py",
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
    assert lint_common.changed_scope(tree, ["base/config/c.py"], inputs=("base/config/",)) is None
    assert lint_common.changed_scope(tree, ["base/config/c.py"]) == {"base/config/c.py"}


def test_changed_scope_rejects_a_path_that_does_not_exist(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match=r"not found: typo\.py"):
        lint_common.changed_scope(source_tree(tmp_path), ["typo.py"])


def test_changed_scope_accepts_a_tracked_symlink_whose_target_is_gone(tmp_path: Path) -> None:
    """pre-commit hands a hook every tracked path that still exists as an entry, a dangling
    symlink included; `--all-files` must not die on one."""
    (tmp_path / "dangling.py").symlink_to(tmp_path / "missing.py")
    assert lint_common.changed_scope(source_tree(tmp_path), ["dangling.py"]) == {"dangling.py"}


def test_restrict_keeps_only_the_changed_files(tmp_path: Path) -> None:
    paths = [tmp_path / "a.py", tmp_path / "b.py"]
    assert lint_common.restrict(paths, None, tmp_path) == paths
    assert lint_common.restrict(paths, frozenset({"b.py"}), tmp_path) == [tmp_path / "b.py"]


# ── every lint: the same verdict for a changed file, none for an unchanged one ───


@dataclass
class Case:
    module: ModuleType
    bad_path: str
    bad_source: str
    clean_path: str = ""
    extra: dict[str, str] = field(default_factory=dict[str, str])
    needs_git: bool = False
    # meiva:note
    # The lint's baseline counts reads over the whole tree, so its `--only` compares the
    # whole tree too: a count inside a subset says nothing, and a scoped comparison would
    # pass a new read here while CI fails it.
    judges_whole_tree: bool = False
    # How to call `module.main` when the rule takes its application inputs injected.
    call: Callable[..., int] | None = None
    # meiva:note
    # A strict rule takes the checkout's reads from its entry, so the driver hands it a tree over
    # the scratch repository exactly as `*_cli.py` hands it one over this checkout.
    needs_tree: bool = False

    def clean(self) -> str:
        return self.clean_path or str(
            Path(self.bad_path).with_name("clean" + Path(self.bad_path).suffix)
        )


_CJK = chr(0x4E2D)
_TAILNET_IP = ".".join(["100", "64", "1", "2"])  # spelled in pieces: the lint scans this file too
_DOMAIN_OWNER = "_".join(["owner", "runtime"])  # spelled in pieces: the lint scans this file too

CASES = [
    Case(
        logger_add_diagnose,
        "base/x.py",
        "from loguru import logger\nlogger.add('a.log')\n",
    ),
    Case(
        loguru_format,
        "base/x.py",
        "from loguru import logger\nlogger.warning('x %s', 1)\n",
    ),
    Case(
        no_terminated_writes,
        "base/x.py",
        "cur.execute(\"UPDATE agents_meta SET status = 'terminated' WHERE id = %s\", (a,))\n",
    ),
    Case(
        no_os_environ,
        "base/tests/test_x.py",
        'def test_x(monkeypatch):\n    monkeypatch.setenv("A", "x")\n',
        call=partial(
            no_os_environ.main, managed_aliases=lambda: frozenset({"A"}), policy_root=_REPO_ROOT
        ),
    ),
    Case(
        turn_scoped_config,
        "agent/x.py",
        "from base.config import settings\nx = settings.agent.fixture_field\n",
        # The rule asks its caller which fields are per-agent; a field of its own keeps the
        # case independent of whatever the application's config registry holds today.
        call=partial(
            turn_scoped_config.main,
            per_agent_field_names=lambda: {"fixture_field"},
            policy_root=_REPO_ROOT,
        ),
    ),
    Case(
        clock_lattice_cli,
        "ops/x.py",
        "_SOME_REAP_GRACE_S = 100.0\n",
        call=partial(
            clock_lattice_cli.main,
            scan_dirs=select_packages(roles_at(_REPO_ROOT), "application", "tooling"),
            lattice=clock_lattice.Lattice((), {}, frozenset()),
        ),
    ),
    Case(
        no_plugin_wrap,
        "meiva_builtins/plugins/demo/plugin.py",
        "meiva.files.read = my_read\n",
        needs_tree=True,
    ),
    Case(
        pool_keepalives,
        "scripts/x.py",
        "pool = ConnectionPool(url, min_size=1, max_size=2, open=True)\n",
    ),
    Case(
        fixture_scope,
        "tests/sub/conftest.py",
        '@pytest.fixture(scope="session")\ndef _unset():\n    os.environ.pop("MEIVA_HOME", None)\n    yield\n',
        extra={"pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'},
    ),
    Case(
        host_platform_marks,
        "tests/test_host_read.py",
        "import sys\n\n\ndef test_x():\n    assert sys.platform == 'linux'\n",
        extra={"pyproject.toml": '[tool.pytest.ini_options]\ntestpaths = ["tests"]\n'},
        judges_whole_tree=True,
    ),
    Case(
        no_script_sibling_imports,
        "tools/runner.py",
        "from helper import VALUE\n\n\ndef main() -> int:\n    return 0\n\n\n"
        'if __name__ == "__main__":\n    main()\n',
        extra={"tools/helper.py": "VALUE = 1\n"},
    ),
    Case(
        async_no_sync_blocking,
        "gateway/x.py",
        "import time\n\n\nasync def f():\n    time.sleep(1)\n",
        call=partial(async_no_sync_blocking.main, repo_blocking_helpers=frozenset()),
    ),
    Case(
        hermetic_transactions,
        "base/x.py",
        "from base.db.transaction import write_transaction\nimport time\n\nwith write_transaction(pool):\n    time.sleep(1)\n",
    ),
    Case(
        time_bomb,
        "tests/test_a.py",
        "def test_x():\n    f(since='2026-09-06')\n",
    ),
    Case(lint_no_cjk, "docs/a.md", f"{_CJK}\n", needs_git=True),
    Case(
        lint_no_tailnet,
        "docs/a.md",
        f"see {_TAILNET_IP}\n",
        needs_git=True,
    ),
    Case(
        lint_no_domain_owner,
        "docs/a.md",
        f"import {_DOMAIN_OWNER}\n",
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
        "tests",
        "base/lm",
        "meiva_builtins/plugins",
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

    call = case.call or lint.main
    reads = {"reads": source_tree(fake_repo)} if case.needs_tree else {}
    main: Callable[[list[str]], int] = partial(call, repo_root=fake_repo, **reads)
    assert main([]) == 1, "the sample must be a violation the full scan reports"
    assert main(["--only", case.bad_path]) == 1, "a changed file gets the full scan's verdict"
    # meiva:note
    # A whole-tree lint keeps an unrelated red in the tree: the price of judging by counts.
    unrelated = 1 if case.judges_whole_tree else 0
    assert main(["--only", case.clean()]) == unrelated, "a file that did not change is not judged"
    assert main(["--only", case.clean(), _TOOLING]) == 1, "a tooling edit widens to the full scan"
    assert main(["--only"]) == 0, "nothing changed, nothing to judge"


# ── the lints with their own `--only` plumbing ──────────────────────────────


def test_code_structure_turns_changed_files_into_explicit_targets(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "base").mkdir()
    (tmp_path / "base/a.py").write_text("x = 1\n")
    (tmp_path / "base/b.py").write_text("x = 1\n" * 801)
    directory = tmp_path / "scripts/structure/baseline"
    directory.mkdir(parents=True)
    (directory / "README.md").write_text("Structure baseline shards.\n")
    (tmp_path / "meizel.policy.toml").write_text('[lint]\ntooling = ["scripts/structure/"]\n')
    for args in (
        ("init", "--quiet"),
        ("add", "-A"),
        (
            "-c",
            "user.name=Structure test",
            "-c",
            "user.email=test@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "--quiet",
            "-m",
            "Scratch gate",
        ),
    ):
        run_bounded(
            ["git", "-C", str(tmp_path), *args], timeout=30, capture_output=True
        ).check_returncode()
    main = partial(
        code_structure.main, parse_ast=ast.parse, repo_root=tmp_path, baseline_base="HEAD"
    )
    assert main([]) == 1
    assert "base/b.py:801:" in capsys.readouterr().out
    assert main(["--only", "base/b.py"]) == 1
    assert main(["--only", "base/a.py"]) == 0
    assert main(["--only", "base/a.py", "scripts/structure/baseline/README.md"]) == 1
    assert main(["--only"]) == 0


def test_zombie_ignores_checks_only_the_changed_python_files(tmp_path: Path) -> None:
    from scripts.lint.diagnostics import zombie_pyright_ignores as zombie

    for rel in ("a.py", "notes.md", "pyproject.toml"):
        (tmp_path / rel).write_text("x\n")
    assert zombie.changed_python(None, repo_root=tmp_path) is None
    assert zombie.changed_python(["a.py", "notes.md"], repo_root=tmp_path) == ["a.py"]
    # The tier configuration the ignores are judged against is an input.
    assert zombie.changed_python(["a.py", "pyproject.toml"], repo_root=tmp_path) is None


def test_a_module_is_built_when_first_reached_and_only_once() -> None:
    from scripts.structure.lazy_modules import ModuleMap

    built: list[str] = []

    def build(name: str) -> str | None:
        built.append(name)
        return None if name == "empty" else name.upper()

    modules = ModuleMap(lambda name: name in {"a", "empty"}, build)
    assert "a" in modules and "missing" not in modules
    assert built == [], "asking whether a module exists must not build it"
    assert modules.get("a") == "A" and modules["a"] == "A"
    assert built == ["a"], "a module is built once"
    assert modules.get("missing") is None
    assert modules.get("empty") is None
    with pytest.raises(KeyError):
        modules["empty"]
