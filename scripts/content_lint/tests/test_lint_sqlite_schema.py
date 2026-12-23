from pathlib import Path

import pytest

from scripts.content_lint.lint_sqlite_schema import main


@pytest.mark.parametrize(
    "sql",
    [
        "create table sample (id INTEGER);",
        "PRAGMA user_version;",
    ],
)
def test_feature_sql_cannot_change_or_read_schema_version(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sql: str
) -> None:
    path = tmp_path / "feature.py"
    path.write_text(f"# fixture\nsql = {sql!r}\n")

    assert main([str(path)], repo_root=tmp_path) == 1
    assert capsys.readouterr().out.startswith("feature.py:2: SQLite ")


@pytest.mark.parametrize(
    ("name", "sql", "status"),
    [
        ("meiva_meta_harness/storage/schemas/agent.py", "CREATE TABLE sample (id INTEGER);", 0),
        ("base/db/sqlite/schema.py", "PRAGMA user_version = 1;", 0),
        ("base/db/sqlite/schema.py", "CREATE TABLE sample (id INTEGER);", 1),
        ("pkg/tests/seed.py", "CREATE TABLE sample (id INTEGER);", 0),
    ],
)
def test_schema_boundaries(tmp_path: Path, name: str, sql: str, status: int) -> None:
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_text(f"sql = {sql!r}\n")

    assert main([name], repo_root=tmp_path) == status
