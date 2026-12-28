from __future__ import annotations

import pytest

from meiva_harness.agent.execution.agent_traceback import format_agent_traceback


def _raised(exc: BaseException) -> BaseException:
    with pytest.raises(type(exc)) as caught:
        raise exc
    return caught.value


def test_a_message_keeps_its_own_caret_and_rule_lines() -> None:
    message = "syntax error at or near bar\nLINE 1: select foo bar\n               ^\nTitle\n~~~~~"

    assert format_agent_traceback(_raised(ValueError(message))) == f"ValueError: {message}\n"


def test_a_syntax_error_quotes_its_line_without_caret_markers() -> None:
    error = SyntaxError("invalid syntax", ("<agent_code>", 2, 5, "x = = 1\n", 2, 6))

    assert format_agent_traceback(error) == (
        '  File "<agent_code>", line 2\n    x = = 1\nSyntaxError: invalid syntax\n'
    )


def test_every_member_of_a_nested_group_is_rendered() -> None:
    nested = ExceptionGroup("inner", [KeyError("deep"), OSError("disk")])

    rendered = format_agent_traceback(_raised(ExceptionGroup("outer", [ValueError("a"), nested])))

    for line in ("outer (2 sub-exceptions)", "ValueError: a", "KeyError: 'deep'", "OSError: disk"):
        assert line in rendered


def test_a_chain_longer_than_the_recursion_limit_is_rendered() -> None:
    error = ValueError("first")
    for number in range(5_000):
        later = ValueError(f"attempt {number}")
        later.__context__ = error
        error = later

    rendered = format_agent_traceback(error)

    assert rendered.startswith("ValueError: first\n")
    assert rendered.endswith("ValueError: attempt 4999\n")
