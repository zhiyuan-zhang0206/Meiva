# meiva:note
# End-to-end coverage of the ambient-state rule (Rule 9) through lcs.main(): a new site fails
# and a stale list entry fails. Rule semantics live in the checker's own tests (scripts.rules.state.ambient_state).

from __future__ import annotations

import ast
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs

# meiva:note
# The shape of the `[ambient-state]` tables, as this repository's `meizel.policy.toml` declares it
# under `[sections]`: a fixture checkout states it the same way.
_AMBIENT_SECTIONS = (
    "[sections.ambient-state]\n"
    'sink-callees = "names"\n'
    'sink-callee-suffixes = "names"\n'
    'wiring-callees = "names"\n'
    'pure-callees = "names"\n'
    'pure-chain-callees = "names"\n'
    'skill-script-patterns = "names"\n'
    'sink-facades = "reasons"\n'
    'pure-repo-callees = "reasons"\n'
    'sites = "reasons"\n'
    "\n"
)


def _write(root: pathlib.Path, name: str, content: str) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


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


@pytest.fixture
def _repo(tmp_path: pathlib.Path) -> pathlib.Path:
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "commit", "--quiet", "--allow-empty", "-m", "Comparison commit")
    return tmp_path


def test_a_new_ambient_site_fails_with_its_rule_and_the_way_out(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "base/state.py", "_REGISTRY = {}\n")

    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "base/state.py:1:" in output
    assert "`ambient-container` `_REGISTRY`" in output
    assert "inject what is read to decide" in output


def test_schedules_are_governed_by_this_rule_only(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`schedules/` joins Rule 9's scope; the other AST rules still stop at the packages."""
    _write(
        _repo,
        "schedules/daily.py",
        "from typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    import x\n\n_STATE = {}\n",
    )
    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 1
    assert "schedules/daily.py:6:" in capsys.readouterr().out


def test_tests_skill_scripts_and_main_blocks_are_not_scanned(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # meiva:note
    # The rule reads the policy of the checkout it judges, so this fixture states the pattern that
    # makes a skill's scripts the skill's own business — `meizel.policy.toml` owns it.
    _write(
        _repo,
        "meizel.policy.toml",
        _AMBIENT_SECTIONS
        + '[ambient-state]\nskill-script-patterns = ["^meiva_builtins/skills/"]\n',
    )
    _write(_repo, "meiva_meta_harness/tests/base/test_state.py", "_REGISTRY = {}\n")
    _write(_repo, "meiva_builtins/skills/web/scripts/run.py", "_REGISTRY = {}\nmain()\n")
    _write(_repo, "base/__main__.py", "_REGISTRY = {}\n")
    _write(_repo, "base/cli.py", 'if __name__ == "__main__":\n    run()\n')

    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


# --- the closed lists -------------------------------------------------------------------------------


def test_a_list_entry_whose_site_is_gone_fails_the_gate(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        _repo,
        "meizel.policy.toml",
        _AMBIENT_SECTIONS
        + '[ambient-state.sites]\n"base/state.py::hidden-singleton:table" = "static"\n',
    )
    _write(_repo, "base/state.py", "from functools import cache\n\n@cache\ndef table(): ...\n")
    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""

    _write(_repo, "base/state.py", "VALUE = 1\n")
    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 1
    assert "stale ambient_state list entry base/state.py::hidden-singleton:table" in (
        capsys.readouterr().out
    )


def test_a_list_entry_for_a_deleted_file_fails_the_gate(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(
        _repo,
        "meizel.policy.toml",
        _AMBIENT_SECTIONS
        + '[ambient-state.sink-facades]\n"base/log/sink.py" = "the log sink\'s buffer"\n',
    )

    assert lcs.main([], repo_root=_repo, comparison_base="HEAD", parse_ast=ast.parse) == 1
    assert "base/log/sink.py:1: stale ambient_state list entry — the file no longer exists" in (
        capsys.readouterr().out
    )
