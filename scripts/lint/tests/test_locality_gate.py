"""Strict locality gate wiring: no baseline fields, including after renames.

Historical empty fields are readable but never permit measured sites.
"""

from __future__ import annotations

import ast
import json
import pathlib
import subprocess

import pytest

from scripts.lint import code_structure as lcs
from scripts.rules.owners import decisions
from scripts.structure import baseline_shards, locality


def _write(root: pathlib.Path, name: str, content: str) -> pathlib.Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _baseline(root: pathlib.Path, sections: dict[str, dict[str, int]] | None = None) -> None:
    directory = root / baseline_shards.SHARD_DIR
    directory.mkdir(parents=True, exist_ok=True)
    for path in directory.glob("*.json"):
        path.unlink()
    (directory / "README.md").write_text("Structure baseline shards.\n", encoding="utf-8")
    if sections is not None:
        _write(root, f"{baseline_shards.SHARD_DIR}/legacy.json", json.dumps(sections))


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
    """An explicit repo root, with an all-empty baseline already in place."""
    _baseline(tmp_path)
    _commit_baseline(tmp_path, "Empty baseline")
    return tmp_path


def _commit_baseline(repo: pathlib.Path, message: str) -> None:
    _git(repo, "init", "--quiet")
    _git(repo, "add", baseline_shards.SHARD_DIR)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", message)


def test_a_new_dial_in_a_governed_module_fails_directly(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "services/db.py", "import psycopg\ndef dial():\n    psycopg.connect('dsn')\n")
    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert (
        "services/db.py:3: bypasses the single owner of `postgres-dial`" in capsys.readouterr().out
    )


def test_a_docs_twin_does_not_change_a_clean_module_owner(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "base/db.py", "def _restore(): ...\n")
    _write(_repo, "base/user.py", "from base.db import _restore\n")
    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 0
    _write(_repo, "base/db/db.meiva.okf.md", "# docs\n")
    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("kind", locality.STRICT_SECTIONS)
@pytest.mark.parametrize("entries", [{}, {"services/importer.py::base._priv": 1}])
def test_current_retired_fields_cannot_permit_sites(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str], kind: str, entries: dict[str, int]
) -> None:
    _baseline(_repo, {kind: entries})
    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 1
    assert f"unknown section '{kind}'" in capsys.readouterr().err


def test_renaming_an_owner_bypass_still_fails_directly(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    dial = "import psycopg\ndef dial():\n    psycopg.connect('dsn')\n"
    _write(_repo, "services/importer.py", dial)
    _commit_baseline(_repo, "No locality allowance")
    _git(_repo, "add", "-A")
    _git(_repo, "commit", "--quiet", "-m", "Original bypass")
    _git(_repo, "mv", "services/importer.py", "services/importer_moved.py")
    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 1
    output = capsys.readouterr().out
    assert "services/importer_moved.py:3: bypasses the single owner of `postgres-dial`" in output
    assert "migrate the baseline" not in output


# meiva:note
# A bypass line names the site, the decision and the repair (asserted above); the reason it is
# printed with, what the site now owns and the rule's document make the failure a handover rather
# than a label. Asserted on fragments, so the wording stays free to change.
def test_a_bypass_line_carries_the_reason_and_the_rule_document(
    _repo: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _write(_repo, "services/db.py", "import psycopg\ndef dial():\n    psycopg.connect('dsn')\n")

    assert lcs.main([], repo_root=_repo, baseline_base="HEAD", parse_ast=ast.parse) == 1
    out = capsys.readouterr().out

    assert "second transport posture" in out
    assert "whoever dials here now owns that posture" in out
    assert "docs/conventions/python-conventions.md" in out


# meiva:note
# Presence is a filesystem fact, not a decode: an exempted module that exists but is not UTF-8 still
# counts as present, so a stale exemption is reported as a deletion rather than as a read failure.
def test_existing_files_counts_an_undecodable_allowed_module(tmp_path: pathlib.Path) -> None:
    binary = tmp_path / "gateway" / "binary.py"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\xff\xfe not utf-8")
    decision = decisions.Decision(
        owners=frozenset(),
        find=lambda _tree, _roots: [],
        fix="use the owner",
        why="one owner keeps the posture",
        allowed={
            "gateway/binary.py": "historical exemption",
            "gateway/gone.py": "historical exemption",
        },
    )

    assert lcs.existing_files(tmp_path, {"fake-decision": decision}) == {"gateway/binary.py"}
