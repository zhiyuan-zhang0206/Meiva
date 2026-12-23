import importlib
import sys
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import pytest

from base.host.proc import run_bounded
from scripts.audit import module_moves as gate


@pytest.fixture
def move_checkout(tmp_path: Path) -> Iterator[tuple[Path, str]]:
    package = f"audit_move_{uuid4().hex}"
    source = tmp_path / package
    source.mkdir()
    (source / "__init__.py").write_text("", encoding="utf-8")
    (source / "module.py").write_text("def present() -> None: ...\n", encoding="utf-8")
    run_bounded(
        ["git", "init", "--quiet"], timeout=10, capture_output=True, cwd=tmp_path
    ).check_returncode()
    owned_path = str(tmp_path)
    sys.path.insert(0, owned_path)
    importlib.invalidate_caches()
    try:
        yield tmp_path, package
    finally:
        sys.path.remove(owned_path)


def _audit(checkout: tuple[Path, str], files: dict[str, str], *, target: str | None = None) -> int:
    root, package = checkout
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    run_bounded(["git", "add", "."], timeout=10, capture_output=True, cwd=root).check_returncode()
    return gate.main([f"pkg_old.mod_name={target or package + '.module'}"], repo_root=root)


def test_reports_dotted_parent_import_and_slash_lines(
    move_checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _audit(
            move_checkout,
            {
                "references.txt": (
                    "import pkg_old.mod_name\n"
                    "from pkg_old import mod_name\n"
                    "See pkg_old/mod_name.py for details.\n"
                )
            },
        )
        == 1
    )
    output = capsys.readouterr().out
    assert [row for row in output.splitlines() if ": old reference" in row] == [
        f"references.txt:{line}: old reference to pkg_old.mod_name" for line in (1, 2, 3)
    ]
    assert "3 old references" in output
    assert output.endswith("AUDIT: FAIL\n")


def test_history_reads_ignore_quoted_and_bare_operands(
    move_checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _audit(
            move_checkout,
            {
                "history.sh": (
                    'git show "$SHA:pkg_old/mod_name.py" > moved/module.py\n'
                    "git show bd6b15ed0:pkg_old/mod_name.py > moved/module.py\n"
                )
            },
        )
        == 0
    )
    assert "0 old references" in capsys.readouterr().out


@pytest.mark.parametrize(
    "text",
    [
        "pkg_old/mod_name.pyc",
        "other.pkg_old/mod_name.py",
    ],
)
def test_ignores_unrelated_or_inexact_paths(move_checkout: tuple[Path, str], text: str) -> None:
    assert _audit(move_checkout, {"references.txt": text}) == 0


def test_frozen_history_is_excluded_but_live_docs_fail(
    move_checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert (
        _audit(
            move_checkout,
            {
                "docs/decisions/x.md": "pkg_old.mod_name\n",
                "docs/postmortems/y.md": "pkg_old.mod_name\n",
                "pkg_new/queries.sql": "-- pkg_old.mod_name\n",
                "base/packages/docs/notes.py": "# pkg_old.mod_name\n",
            },
        )
        == 1
    )
    output = capsys.readouterr().out
    assert "docs/decisions/x.md:" not in output
    assert "docs/postmortems/y.md:" not in output
    assert "pkg_new/queries.sql:1: old reference" in output
    assert "base/packages/docs/notes.py:1: old reference" in output


def test_reports_unknown_names_at_the_new_module(
    move_checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    _, package = move_checkout
    assert (
        _audit(move_checkout, {"consumer.py": f"from {package}.module import no_such_name_xyz\n"})
        == 1
    )
    assert "missing=['no_such_name_xyz']" in capsys.readouterr().out


def test_existing_names_in_multiline_imports_and_quoted_targets_pass(
    move_checkout: tuple[Path, str], capsys: pytest.CaptureFixture[str]
) -> None:
    _, package = move_checkout
    assert (
        _audit(
            move_checkout,
            {
                "consumer.py": f"from {package}.module import (\n    present,\n)\n",
                "target.txt": f'"{package}.module.present"\n',
            },
        )
        == 0
    )
    assert "1 referenced names, missing=[]" in capsys.readouterr().out
