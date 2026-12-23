# meiva:note
# `scripts/rules/language/no_script_sibling_imports.py` — the PYTHONSAFEPATH sibling-import guard.
#
# A script-mode file (main block or python/uv shebang) may not import a
# same-directory sibling unless a `sys.path.insert` / `sys.path.append` call
# runs before it — module top (including top-level containers) or earlier in
# the same function. See the script header for the full rule and scope.

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from scripts.rules.language import no_script_sibling_imports as _lint


@pytest.fixture()
def scan_tmp(tmp_path: Path) -> Path:
    """A scratch tree the lint scans; fixtures never touch the real repo."""
    return tmp_path


def _write(scan_tmp: Path, rel: str, body: str) -> Path:
    p = scan_tmp / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(textwrap.dedent(body), encoding="utf-8")
    return p


def _errors(scan_tmp: Path, rel: str, body: str) -> list[str]:
    return _lint.scan_file(_write(scan_tmp, rel, body), root=scan_tmp)


# meiva:note
# All bodies are assembled at one uniform indentation so dedent produces a
# meiva:note
# valid module (mixed template indentation would leave stray leading spaces
# meiva:note
# and parse as IndentationError).
def _script(imports: str, guard: str = "") -> str:
    return textwrap.dedent(
        f"""\
        {guard}{imports}
        import sys

        def main() -> int:
            return 0

        if __name__ == "__main__":
            sys.exit(main())
        """
    )


# meiva:note
# feed.py pattern: `if str(_HERE) not in sys.path: sys.path.insert(...)`.
def test_guard_inside_top_level_if_is_accepted(scan_tmp: Path) -> None:
    _write(scan_tmp, "mail/_imap.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        import sys
        from pathlib import Path

        _HERE = str(Path(__file__).resolve().parent)
        if _HERE not in sys.path:
            sys.path.insert(0, _HERE)

        from _imap import VALUE

        def main() -> int:
            return 0

        if __name__ == "__main__":
            sys.exit(main())
        """
    )
    errs = _errors(scan_tmp, "mail/feed.py", body)
    assert errs == []


def test_shebang_script_without_guard_is_rejected(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        #!/usr/bin/env python3
        from helper import VALUE

        print(VALUE)
        """
    )
    errs = _errors(scan_tmp, "tools/probe.py", body)
    assert len(errs) == 1
    assert "tools/probe.py:2" in errs[0]


def test_main_returns_nonzero_on_violation(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    bad = _write(scan_tmp, "tools/runner.py", _script("from helper import VALUE"))
    assert _lint.main([str(bad)], repo_root=scan_tmp) == 1
    good = _write(
        scan_tmp,
        "tools/clean.py",
        """
        VALUE = 1

        def main() -> int:
            return 0
        """,
    )
    assert _lint.main([str(good)], repo_root=scan_tmp) == 0


# meiva:note
# A typo'd explicit path must fail the gate, not pass as a silent empty scan.
def test_explicit_missing_target_is_an_error(
    scan_tmp: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    good = _write(scan_tmp, "tools/clean.py", "VALUE = 1\n")
    missing = tmp_path / "typo.py"
    assert _lint.main([str(missing)], repo_root=scan_tmp) == 1
    assert str(missing) in capsys.readouterr().err
    assert _lint.main([str(good), str(missing)], repo_root=scan_tmp) == 1


# meiva:note
# A test file is pytest-managed: the same body that a rule file fails passes through the scan, and
# the file-level reader still reports it.
def test_the_scan_skips_the_paths_the_rule_does_not_judge(scan_tmp: Path) -> None:
    _write(scan_tmp, "pkg/helper.py", "VALUE = 1\n")
    _write(scan_tmp, "tests/helper.py", "VALUE = 1\n")
    judged = _write(scan_tmp, "pkg/runner.py", _script("import helper"))
    skipped = _write(scan_tmp, "tests/runner.py", _script("import helper"))
    assert _lint.main([str(judged)], repo_root=scan_tmp) == 1
    assert _lint.main([str(skipped)], repo_root=scan_tmp) == 0
    assert _lint.scan_file(skipped, root=scan_tmp) != []
