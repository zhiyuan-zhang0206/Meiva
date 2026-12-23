from pathlib import Path

from scripts.structure.imports.fixture_scopes import (
    Declaration,
    Scope,
    declarations,
    discover_scopes,
)


def test_declarations_preserve_each_source_before_scopes_are_merged(tmp_path: Path) -> None:
    for directory, path in [
        ("meiva_harness/agent", "tests/test_one.py"),
        ("meiva_meta_harness", "tests/base/test_two.py"),
    ]:
        target = tmp_path / directory / "path_scopes.toml"
        target.parent.mkdir(parents=True)
        target.write_text(f'"tests.fixtures.shared" = ["{path}"]\n')
    assert declarations(tmp_path) == (
        Declaration(
            "meiva_harness/agent/path_scopes.toml",
            "tests.fixtures.shared",
            ("meiva_harness/agent/tests/test_one.py",),
        ),
        Declaration(
            "meiva_meta_harness/path_scopes.toml",
            "tests.fixtures.shared",
            ("meiva_meta_harness/tests/base/test_two.py",),
        ),
    )
    assert discover_scopes(tmp_path) == {
        "tests.fixtures.shared": Scope(
            ("meiva_harness/agent/tests/test_one.py", "meiva_meta_harness/tests/base/test_two.py")
        )
    }
