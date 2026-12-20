from pathlib import Path

import pytest

from scripts.content_lint.lint_sqlite_schema import main


@pytest.mark.parametrize(
    "sql",
    [
        "create table sample (id INTEGER);",
        "CREATE\nUNIQUE INDEX idx ON sample (id);",
        "CREATE TEMP VIEW sample AS SELECT 1;",
        "CREATE TRIGGER example AFTER INSERT ON sample BEGIN SELECT 1; END;",
        "-- setup\nCREATE VIRTUAL TABLE sample USING fts5(body);",
        "SELECT 1; /* schema change */ ALTER TABLE sample ADD COLUMN body TEXT;",
        "DROP INDEX idx;",
        "PRAGMA user_version;",
        'Pragma "main"."user_version" = 3;',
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
        ("meiva_meta_harness/storage/schemas/agent.py", "PRAGMA user_version = 1;", 1),
        ("base/db/sqlite/schema.py", "PRAGMA user_version = 1;", 0),
        ("base/db/sqlite/schema.py", "CREATE TABLE sample (id INTEGER);", 1),
        ("meiva_harness/storage/schema.py", "CREATE TABLE sample (id INTEGER);", 0),
        ("pkg/tests/seed.py", "CREATE TABLE sample (id INTEGER);", 0),
        ("pkg/test_seed.py", "PRAGMA user_version = 1;", 0),
        ("pkg/feature.py", "SELECT name FROM sqlite_schema;", 0),
    ],
)
def test_schema_boundaries(tmp_path: Path, name: str, sql: str, status: int) -> None:
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_text(f"sql = {sql!r}\n")

    assert main([name], repo_root=tmp_path) == status


def test_inline_sql_expressions(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    path = tmp_path / "feature.py"
    path.write_text(
        "# CREATE TABLE is documented here.\n"
        'conn.execute("CREATE " "TABLE sample (id INTEGER)")\n'
        'conn.execute(f"PRAGMA user_version = {version}")\n'
    )

    assert main(["feature.py"], repo_root=tmp_path) == 1
    assert [line.split(":")[1] for line in capsys.readouterr().out.splitlines()] == ["2", "3"]
