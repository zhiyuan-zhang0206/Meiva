from hashlib import sha256
from pathlib import Path

import pytest

from base.deploy.schema.migration_layout import git_probe
from scripts.content_lint.forward_history import check_forward_history

_NAME = "20261130T120000_forward-test"
_OTHER_NAME = "20261130T120001_other"
_BODY = b"CREATE TABLE public.forward_test (id int);\n"
_DIGEST = sha256(_BODY).hexdigest()


def _manifest(repo: Path, declarations: str) -> None:
    path = repo / "base/deploy/schema/forward_markers.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    _ = path.write_text(f"FORWARD_MIGRATIONS: tuple[ForwardMigration, ...] = ({declarations})")


def _declaration(name: str, digest: str) -> str:
    return f"ForwardMigration(name={name!r}, sql_sha256={digest!r}),"


@pytest.fixture
def forward_repo(tmp_path: Path) -> Path:
    migrations = tmp_path / "migrations"
    migrations.mkdir()
    _ = (migrations / f"{_NAME}.sql").write_bytes(_BODY)
    _manifest(tmp_path, _declaration(_NAME, _DIGEST))
    for args in (
        ["init", "-q"],
        ["add", "-A"],
        ["-c", "user.name=Test", "-c", "user.email=test@example.org", "commit", "-qm", "Base"],
    ):
        result = git_probe(args, cwd=tmp_path)
        assert result.returncode == 0, result.stderr
    return migrations


def test_forward_history_allows_directory_only_move(forward_repo: Path) -> None:
    new_dir = forward_repo / "2026/11/30"
    new_dir.mkdir(parents=True)
    _ = (forward_repo / f"{_NAME}.sql").rename(new_dir / f"{_NAME}.sql")
    assert check_forward_history(forward_repo.parent, forward_repo, "HEAD") == []


def test_forward_history_blocks_removal_and_reset_folding(forward_repo: Path) -> None:
    _manifest(forward_repo.parent, "")
    (forward_repo / f"{_NAME}.sql").unlink()
    assert check_forward_history(
        forward_repo.parent, forward_repo, "HEAD", reset_names=frozenset({_NAME})
    ) == [
        f"{_NAME}: registered forward marker was removed or renamed",
        f"{_NAME}: registered forward marker cannot enter frozen reset history",
    ]


def test_forward_history_blocks_updated_manifest_digest(forward_repo: Path) -> None:
    replacement = b"SELECT 1;"
    _ = (forward_repo / f"{_NAME}.sql").write_bytes(replacement)
    _manifest(forward_repo.parent, _declaration(_NAME, sha256(replacement).hexdigest()))
    assert check_forward_history(forward_repo.parent, forward_repo, "HEAD") == [
        f"{_NAME}: registered forward SQL digest changed"
    ]


def test_forward_history_blocks_sql_as_ordinary_migration_under_another_name(
    forward_repo: Path,
) -> None:
    _ = (forward_repo / f"{_OTHER_NAME}.sql").write_bytes(_BODY)
    assert check_forward_history(forward_repo.parent, forward_repo, "HEAD") == [
        f"{_OTHER_NAME}: registered forward SQL cannot run as an ordinary migration"
    ]
