# meiva:note
# `scripts/rules/language/script_siblings.py` — the decisions of the PYTHONSAFEPATH sibling-import guard,
# judged from values alone: the repository-relative name, the text, what the directory holds, and
# the path-import scope.

from __future__ import annotations

import textwrap

from scripts.rules.language import script_siblings


def _directory(*files: str, packages: tuple[str, ...] = ()) -> script_siblings.Directory:
    return script_siblings.Directory(frozenset(files), frozenset(packages))


_SCRIPT = textwrap.dedent(
    """\
    import helper
    import sys

    def main() -> int:
        return 0

    if __name__ == "__main__":
        sys.exit(main())
    """
)


def test_a_sibling_the_caller_reports_is_flagged() -> None:
    found = script_siblings.violations("tools/runner.py", _SCRIPT, _directory("helper"), scope=())
    assert len(found) == 1
    assert found[0].startswith("tools/runner.py:1: ")
    assert "`helper`" in found[0]
    assert "sys.path.insert" in found[0]


def test_the_same_source_is_silent_when_no_sibling_exists() -> None:
    assert script_siblings.violations("tools/runner.py", _SCRIPT, _directory(), scope=()) == []


def test_a_module_only_file_is_not_script_mode() -> None:
    source = "import helper\n\nVALUE = 1\n"
    assert (
        script_siblings.violations("tools/runner.py", source, _directory("helper"), scope=()) == []
    )


def test_a_guard_before_the_import_is_enough() -> None:
    source = (
        "import os\nimport sys\n\n"
        "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
        "import helper\n"
    )
    assert (
        script_siblings.violations("tools/runner.py", source, _directory("helper"), scope=()) == []
    )


def test_a_guard_after_the_import_does_not_spare_it() -> None:
    source = textwrap.dedent(
        """\
        import os
        import sys

        import helper

        sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

        def main() -> int:
            return 0

        if __name__ == "__main__":
            sys.exit(main())
        """
    )
    assert (
        len(script_siblings.violations("tools/runner.py", source, _directory("helper"), scope=()))
        == 1
    )
