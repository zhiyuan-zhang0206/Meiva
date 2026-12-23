"""The tests-location lint (`scripts/structure/tests_location.py`): a top-level test must be
registered or prove a root subject LCA; incomplete evidence never certifies placement."""

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.structure import (
    placement,
    tests_location_allowed,
    tests_location_suggest,
)
from scripts.structure import tests_location as tl

_ROOT = pathlib.Path(__file__).resolve().parents[3]
_REGISTERED = {
    "tests/components/base/test_x.py": ("contract", "a registered test the fixtures start from")
}
_PYPROJECT = """\
[project]
name = "sample"
"""
_SOURCES = {
    "pyproject.toml": _PYPROJECT,
    "base/__init__.py": "",
    "base/net/__init__.py": "",
    "base/net/retry.py": "def backoff():\n    return 1\n",
    "meiva_harness/__init__.py": "",
    "meiva_harness/own/__init__.py": "",
    "meiva_harness/own/hosted.py": "def admit():\n    return 1\n",
    "meiva_meta_harness/__init__.py": "",
    "meiva_meta_harness/wake/__init__.py": "",
    "meiva_meta_harness/wake/spawn.py": "def spawn():\n    return 1\n",
    "tests/components/base/test_x.py": "def test_x():\n    pass\n",
}


def _write(root: pathlib.Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _git(root: pathlib.Path, *args: str) -> str:
    return subprocess.run(  # noqa: S603 — fixed test commands, never external input
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.name=Tests location test",
            "-c",
            "user.email=tests-location@example.invalid",
            "-c",
            "commit.gpgsign=false",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _run(
    root: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str] | None = None,
    allowed: dict[str, tuple[str, str]] | None = None,
) -> tuple[int, str, str]:
    status = tl.main(argv or [], repo_root=root, allowed={**_REGISTERED, **(allowed or {})})
    out = capsys.readouterr()
    return status, out.out, out.err


def _make_repo(root: pathlib.Path) -> pathlib.Path:
    """A tracked repository at `root` with one registered top-level test and nothing else."""
    for rel, text in _SOURCES.items():
        _write(root, rel, text)
    _git(root, "init", "--quiet")
    _git(root, "add", "-A")
    return root


@pytest.fixture
def repo(tmp_path: pathlib.Path) -> pathlib.Path:
    return _make_repo(tmp_path)


def _track(root: pathlib.Path, rel: str, text: str = "def test_it():\n    pass\n") -> None:
    _write(root, rel, text)
    _git(root, "add", rel)


# ------------------------------------------------------------------ the verdict (path only)


def test_a_new_top_level_test_is_refused_with_the_fix(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _track(repo, "tests/components/base/test_new.py")
    status, out, err = _run(repo, capsys)
    assert status == 1
    assert out.splitlines()[0].startswith(
        "tests/components/base/test_new.py:1: a top-level test that is not"
    )
    assert "scripts/structure/tests_location.py --suggest tests/components/base/test_new.py" in out
    assert "git mv" in err
    assert "local conftest" in err
    assert "path_scopes.toml" in err  # the autouse fixtures do not follow a move
    assert "Unknown inputs must be resolved" in err


def test_the_same_test_inside_a_package_is_not_this_lints_business(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _track(repo, "base/net/tests/test_new.py")
    _track(repo, "tests/components/base/helpers.py")  # not a test_*.py
    _track(repo, "tests/components/base/conftest.py")
    assert _run(repo, capsys) == (0, "", "")
    assert _run(repo, capsys, ["base/net/tests/test_new.py"]) == (0, "", "")


def test_a_test_in_a_by_design_place_is_never_judged(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for rel in (
        "tests/e2e/test_flow.py",
        "tests/e2e/deep/test_more.py",
        "tests/ui/test_app.py",
        "tests/fixtures/test_plugin.py",
        "tests/factories/test_factory.py",
    ):
        _track(repo, rel)
    assert _run(repo, capsys) == (0, "", "")


def test_an_allowed_test_passes_and_a_file_that_is_gone_makes_its_entry_stale(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _track(repo, "tests/ci/test_workflow.py")
    allowed = {"tests/ci/test_workflow.py": ("contract", "reads .github/workflows/ci.yml")}
    assert _run(repo, capsys, allowed=allowed) == (0, "", "")
    _git(repo, "rm", "-q", "-f", "tests/ci/test_workflow.py")
    status, out, _ = _run(repo, capsys, allowed=allowed)
    assert status == 1
    assert "stale entry `tests/ci/test_workflow.py`: the file no longer exists" in out


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        (("harness", "x"), "has category 'harness'"),
    ],
)
def test_an_allowed_entry_needs_a_known_category_and_a_reason(
    repo: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    entry: tuple[str, str],
    message: str,
) -> None:
    _track(repo, "tests/ci/test_workflow.py")
    status, out, _ = _run(repo, capsys, allowed={"tests/ci/test_workflow.py": entry})
    assert status == 1
    assert message in out


# ------------------------------------------------------------------ explicit paths and --only


def _flagged(out: str) -> list[str]:
    return [line.split(":")[0] for line in out.splitlines() if ":1: a top-level test" in line]


def test_only_judges_the_changed_top_level_tests_and_nothing_else(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _track(repo, "tests/components/base/test_a.py")
    _track(repo, "tests/components/base/test_b.py")
    _track(repo, "base/net/tests/test_p.py")
    status, out, _ = _run(
        repo, capsys, ["--only", "tests/components/base/test_a.py", "base/net/tests/test_p.py"]
    )
    assert status == 1
    assert _flagged(out) == ["tests/components/base/test_a.py"]  # test_b did not change
    assert _run(repo, capsys, ["--only", "tests/components/base/test_x.py"]) == (
        0,
        "",
        "",
    )  # registered
    assert _run(repo, capsys, ["--only", str(repo / "tests/components/base/test_a.py")])[0] == 1


# ------------------------------------------------------------------ where the checkout sits


def test_the_verdicts_do_not_depend_on_where_the_checkout_sits(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every judgment is on the path below the repository root: a checkout under directories
    named `tests`, `e2e`, `tmp`, `build`, `ui` or `fixtures` is judged like one anywhere else."""
    verdicts: list[tuple[int, list[str]]] = []
    for root in (
        tmp_path / "plain",
        tmp_path / "tests" / "e2e" / "tmp" / "build" / "ui" / "fixtures" / "repo",
    ):
        _make_repo(root)
        _track(root, "tests/components/base/test_new.py")
        _track(root, "tests/e2e/test_flow.py")
        _track(root, "tests/ui/test_app.py")
        _track(root, "base/net/tests/test_p.py")
        for argv in ([], ["--only", "tests/components/base/test_new.py", "tests/e2e/test_flow.py"]):
            status, out, _ = _run(root, capsys, argv)
            verdicts.append((status, _flagged(out)))
        status, out, _ = _run(
            root, capsys, ["--only", "tests/e2e/test_flow.py", "tests/ui/test_app.py"]
        )
        verdicts.append((status, _flagged(out)))
    assert verdicts[:3] == verdicts[3:]
    assert verdicts[:3] == [(1, ["tests/components/base/test_new.py"])] * 2 + [(0, [])]


# ------------------------------------------------------------------ the shipped registry


def test_shipped_entries_do_not_bypass_an_available_complete_root_proof() -> None:
    from scripts.structure import placement_evidence

    index = placement.ModuleIndex(_ROOT)
    for rel in tests_location_allowed.ALLOWED:
        tree = ast.parse((_ROOT / rel).read_text(encoding="utf-8"), filename=rel)
        proof = placement_evidence.subject_lca(tree, rel, index)
        assert proof.directory != "", f"{rel} needs no filename entry: its subjects prove root"


# ------------------------------------------------------------------ --suggest (on demand, reads the code)


def _suggest_repo(root: pathlib.Path, text: str) -> str:
    _track(root, "tests/components/agent/test_probe.py", text)
    return tests_location_suggest.suggest("tests/components/agent/test_probe.py", root)


def test_suggest_names_the_lowest_package_that_may_hold_the_test(repo: pathlib.Path) -> None:
    text = "from meiva_harness.own import hosted\nfrom base.net import retry\n\ndef test_a():\n    hosted.admit()\n    retry.backoff()\n"
    message = _suggest_repo(repo, text)
    assert "complete subject LCA is root" in message
    assert "base.net.retry, meiva_harness.own.hosted" in message


@pytest.mark.parametrize(
    "source",
    [
        "from meiva_harness.own import hosted\nfrom base.net import retry\nhosted.admit()\nretry.backoff()\n",
    ],
)
def test_complete_cross_package_subjects_prove_root_without_registration(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str
) -> None:
    _track(repo, "tests/components/agent/test_integration.py", source)
    assert _run(repo, capsys) == (0, "", "")


@pytest.mark.parametrize(
    ("source", "detail"),
    [
        ("from base.net import retry\nretry.backoff()\n", "base/net"),
        (
            "from meiva_harness.own import hosted\nfrom base.net import retry\nimport importlib\nimportlib.import_module(unknown)\n",
            "incomplete",
        ),
    ],
)
def test_root_proof_rejects_local_replacement_weak_and_unknown_evidence(
    repo: pathlib.Path, capsys: pytest.CaptureFixture[str], source: str, detail: str
) -> None:
    _track(repo, "tests/components/agent/test_unproved.py", source)
    status, out, _ = _run(repo, capsys)
    assert status == 1
    assert detail in out
