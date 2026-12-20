"""Tests for the private production-file registry verifier."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from meiva_meta_harness.operations.ops.private_files import verify

_REPO_ROOT = Path(__file__).resolve().parents[5]
_RELATIVE_PATH = Path("ops/private/example.txt")
_CONTENT = b"private production source\n"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    )


def _fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "production"
    source_repo = tmp_path / "archive"
    checked_file = root / _RELATIVE_PATH
    source_file = source_repo / _RELATIVE_PATH
    checked_file.parent.mkdir(parents=True)
    source_file.parent.mkdir(parents=True)
    checked_file.write_bytes(_CONTENT)
    source_file.write_bytes(_CONTENT)

    _git(source_repo, "init", "-b", "main")
    _git(source_repo, "config", "user.email", "test@example.com")
    _git(source_repo, "config", "user.name", "Test")
    _git(source_repo, "add", _RELATIVE_PATH.as_posix())
    _git(source_repo, "commit", "-m", "archive private file")

    manifest = tmp_path / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "version": 1,
                "entries": [
                    {
                        "id": "example",
                        "path": _RELATIVE_PATH.as_posix(),
                        "source": {
                            "kind": "git",
                            "repo": str(source_repo),
                            "treeish": "HEAD",
                        },
                        "sha256": hashlib.sha256(_CONTENT).hexdigest(),
                        "status": "active",
                        "notes": "Test entry.",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    return root, source_repo, manifest


def _run_cli(root: Path, manifest: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "meiva_meta_harness.operations.ops.private_files",
            "verify",
            "--root",
            str(root),
            "--manifest",
            str(manifest),
            *extra_args,
        ],
        cwd=_REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


def test_verify_passes_without_modifying_checked_file(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)
    checked_file = root / _RELATIVE_PATH
    original = checked_file.read_bytes()

    outcomes = verify(root, manifest)

    assert len(outcomes) == 1
    assert outcomes[0].ok is True
    assert outcomes[0].errors == ()
    assert checked_file.read_bytes() == original


def test_verify_reports_missing_file(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)
    (root / _RELATIVE_PATH).unlink()

    outcome = verify(root, manifest)[0]

    assert outcome.ok is False
    assert outcome.errors == ("file is missing",)


def test_verify_allows_modified_file_without_tamper_alert(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)
    (root / _RELATIVE_PATH).write_bytes(b"tampered\n")

    outcome = verify(root, manifest)[0]

    assert outcome.ok is True
    assert outcome.errors == ()


def test_verify_reports_missing_source(tmp_path: Path) -> None:
    root, source_repo, manifest = _fixture(tmp_path)
    source_repo.rename(tmp_path / "moved-archive")

    outcome = verify(root, manifest)[0]

    assert outcome.ok is False
    assert outcome.errors == (f"source git repository is missing: {source_repo}",)


def test_cli_exit_codes_and_json_output(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)

    passed = _run_cli(root, manifest, "--json")

    assert passed.returncode == 0
    assert json.loads(passed.stdout) == [
        {
            "id": "example",
            "path": _RELATIVE_PATH.as_posix(),
            "ok": True,
            "errors": [],
        }
    ]

    (root / _RELATIVE_PATH).unlink()
    failed = _run_cli(root, manifest)

    assert failed.returncode == 1
    assert failed.stdout == f"FAIL example {_RELATIVE_PATH.as_posix()}: file is missing\n"


def test_verify_rejects_invalid_manifest(tmp_path: Path) -> None:
    """A malformed manifest must be rejected loudly, not silently misread."""
    root, _source_repo, manifest = _fixture(tmp_path)
    manifest.write_text(json.dumps({"version": 2, "entries": []}), encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported private-files manifest version"):
        verify(root, manifest)

    manifest.write_text(json.dumps({"version": 1, "entries": {}}), encoding="utf-8")
    with pytest.raises(TypeError, match="manifest entries must be a list"):
        verify(root, manifest)


def test_verify_rejects_path_escape(tmp_path: Path) -> None:
    """An entry path that escapes the checked root must be refused."""
    root, _source_repo, manifest = _fixture(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["path"] = "../../outside.txt"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="path must be relative"):
        verify(root, manifest)

    data["entries"][0]["path"] = "/etc/evil.conf"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    with pytest.raises(ValueError, match="path must be relative"):
        verify(root, manifest)


def test_archived_entry_skips_disk_check(tmp_path: Path) -> None:
    """archived = durable source is the contract; a deleted residue must not
    fail verification forever, while active entries keep the missing-file guard."""
    root, _source_repo, manifest = _fixture(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    entry = data["entries"][0]
    (root / _RELATIVE_PATH).unlink()
    entry["status"] = "archived"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    outcomes = verify(root, manifest)
    assert outcomes[0].ok is True

    entry["status"] = "active"
    manifest.write_text(json.dumps(data), encoding="utf-8")
    outcomes = verify(root, manifest)
    assert outcomes[0].ok is False
    assert outcomes[0].errors == ("file is missing",)


# meiva:note
# Without `--root` the CLI verifies the process home's source checkout. The child's argv is fixed
# and its environment names the home.
def test_cli_defaults_the_root_to_the_homes_source_checkout(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)
    home = tmp_path / "meiva-home"
    home.mkdir()
    shutil.copytree(root, home / "source")

    result = subprocess.run(  # noqa: S603
        [
            sys.executable,
            "-m",
            "meiva_meta_harness.operations.ops.private_files",
            "verify",
            "--manifest",
            str(manifest),
        ],
        cwd=_REPO_ROOT,
        env={**os.environ, "MEIVA_HOME": str(home)},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == f"OK example {_RELATIVE_PATH.as_posix()}\n"


# meiva:note
# A status other than active or archived is refused, never read as one of them.
def test_verify_rejects_an_unsupported_entry_status(tmp_path: Path) -> None:
    root, _source_repo, manifest = _fixture(tmp_path)
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["entries"][0]["status"] = "retired"
    manifest.write_text(json.dumps(data), encoding="utf-8")

    with pytest.raises(ValueError, match="unsupported private-files entry status"):
        verify(root, manifest)


# meiva:note
# A durable source whose bytes drifted is allowed without a tamper alert.
def test_verify_reports_a_source_that_differs_from_the_registered_digest(tmp_path: Path) -> None:
    root, source_repo, manifest = _fixture(tmp_path)
    (source_repo / _RELATIVE_PATH).write_bytes(b"drifted\n")
    _git(source_repo, "commit", "-am", "drift")

    outcome = verify(root, manifest)[0]

    assert outcome.ok is True
    assert outcome.errors == ()
