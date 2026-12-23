# meiva:note
# Locks `scripts/audit/call_sites.py` and the judge behind it: a call is judged by the argument it
# carries, and an argument list the judge cannot read is reported as unproven rather than counted
# either way.
# meiva:link scripts/audit/docs/call-sites.md

from __future__ import annotations

from pathlib import Path

import pytest

from scripts.audit import call_sites as _shell
from scripts.audit.analysis.calls import (
    EMBEDDED,
    MISSING,
    UNPROVEN,
    judge_calls,
    parse_call_spec,
)


def _judge(
    *files: tuple[str, str], specs: str = "build:home"
) -> tuple[list[tuple[str, int, str]], int]:
    findings, judged = judge_calls(files, [parse_call_spec(specs)])
    return [(finding.path, finding.line, finding.verdict) for finding in findings], judged


# meiva:note
# The parameter arrives by name: nothing to report, and the call is still counted. A zero count
# under a spec that names a real function is the reading that says the search did not happen.
def test_a_keyword_argument_satisfies_the_parameter() -> None:
    files = [("caller/go.py", "from base.mod import build\n\n\ndef go():\n    build(home=1)\n")]
    assert _judge(*files) == ([], 1)


def test_a_call_without_the_parameter_is_reported_as_missing() -> None:
    assert _judge(("caller/go.py", "def go(build):\n    build()\n")) == (
        [("caller/go.py", 2, MISSING)],
        1,
    )


# meiva:note
# An expanded argument list proves nothing in either direction, so it is never reported as missing:
# an `--enforce` run stays red only for a call that demonstrably cannot carry the parameter.
@pytest.mark.parametrize(
    "call",
    [
        "build(*args)",
    ],
)
def test_an_expanded_argument_list_is_unproven_not_missing(call: str) -> None:
    assert _judge(("caller/go.py", f"def go(build, args, kwargs):\n    {call}\n")) == (
        [("caller/go.py", 2, UNPROVEN)],
        1,
    )


def _judge_full(
    *files: tuple[str, str], specs: str = "build:home"
) -> list[tuple[str, int, str, str]]:
    findings, _ = judge_calls(files, [parse_call_spec(specs)])
    return [(finding.path, finding.line, finding.verdict, finding.where) for finding in findings]


# meiva:note
# The regression for the shape that reached the merge queue: a `pytester` fixture writes a test
# module into a triple-quoted string and runs it as a subprocess, so the call inside is a string
# constant and no AST walk of the fixture file ever sees a call node. The finding is reported at the
# line of the literal, which is the line a reader can open.
def test_a_call_written_inside_a_pytester_string_is_judged() -> None:
    source = (
        "def test_x(pytester):\n"
        "    pytester.makepyfile(\n"
        '        """\n'
        "import telemetry\n"
        "\n"
        "def test_inner():\n"
        "    telemetry.init_telemetry(pipeline=None)\n"
        '"""\n'
        "    )\n"
    )
    assert _judge_full(
        ("tests/fixtures/ops/pytester_fixture.py", source), specs="init_telemetry:home"
    ) == [("tests/fixtures/ops/pytester_fixture.py", 7, MISSING, EMBEDDED)]


# meiva:note
# The other side of reading strings: prose that names a call is not a call site. Only a literal that
# starts a definition or an import at the beginning of a line is read as a module.
def test_a_prose_string_that_mentions_a_call_is_not_a_finding() -> None:
    source = (
        "def go():\n"
        '    """Call build() once the module is ready.\n'
        "\n"
        "    The pipeline is built by hand here.\n"
        '    """\n'
    )
    assert _judge_full(("caller/prose.py", source)) == []


@pytest.mark.parametrize(
    "text",
    [
        "build",
    ],
)
def test_a_spec_that_does_not_parse_is_an_error_not_an_empty_search(text: str) -> None:
    with pytest.raises(ValueError):
        parse_call_spec(text)


def _tree(tmp_path: Path, text: str = "def go(build):\n    build()\n") -> Path:
    (tmp_path / "caller").mkdir()
    (tmp_path / "caller" / "go.py").write_text(text, encoding="utf-8")
    return tmp_path


def test_enforce_exits_non_zero_for_a_missing_call(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _shell.main(["--root", str(_tree(tmp_path)), "--spec", "build:home", "--enforce"]) == 1
