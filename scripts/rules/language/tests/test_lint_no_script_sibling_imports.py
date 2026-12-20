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

# meiva:note
# This repository's own policy.
_HOST_POLICY = (Path(__file__).resolve().parents[4] / "meizel.policy.toml").read_text(
    encoding="utf-8"
)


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


def test_unguarded_sibling_import_in_script_is_rejected(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    errs = _errors(scan_tmp, "tools/runner.py", _script("from helper import VALUE"))
    assert len(errs) == 1
    assert "tools/runner.py:1" in errs[0]
    assert "helper" in errs[0]
    assert "sys.path.insert" in errs[0]


# meiva:note
# Under meiva_builtins/ a guard is refused by structure Rule 6, so the hint names a package.
def test_meiva_builtins_sibling_import_points_at_a_package_not_a_guard(scan_tmp: Path) -> None:
    (scan_tmp / "meizel.policy.toml").write_text(_HOST_POLICY, encoding="utf-8")
    _write(scan_tmp, "meiva_builtins/skills/demo/reference/helper.py", "VALUE = 1\n")
    errs = _errors(
        scan_tmp,
        "meiva_builtins/skills/demo/reference/runner.py",
        _script("from helper import VALUE"),
    )
    assert len(errs) == 1
    assert "governed package" in errs[0]
    assert "sys.path.insert" not in errs[0]


def test_guard_before_import_is_accepted(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    guard = (
        "import os\n"
        "import sys\n"
        "\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "\n"
    )
    errs = _errors(scan_tmp, "tools/runner.py", _script("from helper import VALUE", guard))
    assert errs == []


def test_guard_after_import_is_rejected(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        import os
        import sys

        from helper import VALUE

        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

        def main() -> int:
            return 0

        if __name__ == "__main__":
            sys.exit(main())
        """
    )
    errs = _errors(scan_tmp, "tools/runner.py", body)
    assert len(errs) == 1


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


# meiva:note
# aggregate.py pattern: the guard immediately precedes the import, in-function.
def test_in_function_guard_before_in_function_import_is_accepted(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        import sys
        from pathlib import Path

        def load() -> int:
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from helper import VALUE

            return VALUE

        if __name__ == "__main__":
            print(load())
        """
    )
    errs = _errors(scan_tmp, "tools/runner.py", body)
    assert errs == []


def test_module_only_file_is_not_flagged(scan_tmp: Path) -> None:
    _write(scan_tmp, "mail/_imap.py", "VALUE = 1\n")
    errs = _errors(
        scan_tmp,
        "mail/_smtp.py",
        """
        from _imap import VALUE

        def send() -> int:
            return VALUE
        """,
    )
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


def test_uv_script_shebang_is_script_mode(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        #!/usr/bin/env -S uv run --script
        from helper import VALUE

        print(VALUE)
        """
    )
    errs = _errors(scan_tmp, "tools/probe.py", body)
    assert len(errs) == 1


# meiva:note
# `from ops.controllers.respawn import X` with a sibling meiva_meta_harness.ops.py FILE resolves
#     to the top-level ops package, not the sibling — a file cannot be a package.
def test_dotted_from_sibling_file_is_not_flagged(scan_tmp: Path) -> None:
    _write(scan_tmp, "health/ops.py", "VALUE = 1\n")
    errs = _errors(
        scan_tmp, "health/restarter.py", _script("from ops.controllers.respawn import VALUE")
    )
    assert errs == []


# meiva:note
# `import platform` with a sibling platform.py resolves to the sibling in
#     script mode — the conservative direction is to flag it.
def test_bare_import_of_sibling_file_is_flagged_even_when_stdlib_shadows(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/platform.py", "VALUE = 1\n")
    errs = _errors(scan_tmp, "tools/probe.py", _script("import platform"))
    assert len(errs) == 1


def test_sibling_package_import_is_rejected(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/pkg/__init__.py", "\n")
    _write(scan_tmp, "tools/pkg/mod.py", "VALUE = 1\n")
    errs = _errors(scan_tmp, "tools/runner.py", _script("from pkg.mod import VALUE"))
    assert len(errs) == 1
    assert "pkg" in errs[0]


def test_type_checking_sibling_import_is_not_flagged(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    body = textwrap.dedent(
        """\
        from typing import TYPE_CHECKING

        if TYPE_CHECKING:
            from helper import VALUE

        import sys

        def main() -> int:
            return 0

        if __name__ == "__main__":
            sys.exit(main())
        """
    )
    errs = _errors(scan_tmp, "tools/runner.py", body)
    assert errs == []


# meiva:note
# A target outside _REPO_ROOT must not crash the run (bare relative_to used
#     to raise ValueError; the lint reports it by absolute path instead).
def test_out_of_repo_path_does_not_crash(
    scan_tmp: Path, tmp_path_factory: pytest.TempPathFactory
) -> None:
    outside = tmp_path_factory.mktemp("outside")
    (outside / "helper.py").write_text("VALUE = 1\n", encoding="utf-8")
    bad = outside / "runner.py"
    bad.write_text(
        textwrap.dedent(
            """\
            #!/usr/bin/env python3
            from helper import VALUE

            print(VALUE)
            """
        ),
        encoding="utf-8",
    )
    assert _lint.main([str(bad)], repo_root=scan_tmp) == 1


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


def test_a_sibling_file_that_is_not_utf8_is_still_a_sibling(scan_tmp: Path) -> None:
    binary = scan_tmp / "tools" / "helper.py"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"\xff\xfe not utf-8")
    errs = _errors(scan_tmp, "tools/runner.py", _script("import helper"))
    assert len(errs) == 1
    assert "helper" in errs[0]


# meiva:note
# A `helper.py` that does not resolve is not a module a script can import.
def test_a_broken_symlink_sibling_is_not_a_module(scan_tmp: Path) -> None:
    (scan_tmp / "tools").mkdir(parents=True)
    broken = scan_tmp / "tools" / "helper.py"
    broken.symlink_to(scan_tmp / "tools" / "missing.py")
    assert _errors(scan_tmp, "tools/runner.py", _script("import helper")) == []


# meiva:note
# A `helper.pyi` types a module; it is not one a script can import.
def test_a_type_stub_sibling_is_not_a_module(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.pyi", "VALUE: int\n")
    assert _errors(scan_tmp, "tools/runner.py", _script("import helper")) == []


# meiva:note
# The rule decides the precedence between a module file and a package of the same name, not the
# order the directory listed its entries in.
def test_a_file_and_a_package_of_the_same_name_resolve_to_the_file(scan_tmp: Path) -> None:
    _write(scan_tmp, "tools/helper.py", "VALUE = 1\n")
    _write(scan_tmp, "tools/helper/__init__.py", "\n")
    assert _errors(scan_tmp, "tools/runner.py", _script("from helper.sub import VALUE")) == []
    assert _errors(scan_tmp, "tools/runner.py", _script("from helper import VALUE")) != []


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
