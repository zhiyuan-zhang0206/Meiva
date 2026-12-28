# meiva:note
# Render exec tracebacks for the agent (`<agent_code>` frames only) and for server logs (unfiltered).
# `register_agent_source` registers the source in `linecache` inside the disposable exec child.
# meiva:link meiva_harness/agent/execution/docs/child-boundaries.md

from __future__ import annotations

import io
import linecache
import traceback
from traceback import FrameSummary, StackSummary, TracebackException

AGENT_CODE_FILENAME = "<agent_code>"

# meiva:note
# An exception message is agent data of any size, and the result envelope has a hard byte ceiling:
# without a bound of its own, one 70 MB message pushes the envelope over it and the run loses its
# state update. The start names the first error of a chain, the end the last.
MAX_TRACEBACK_CHARS = 200_000
_MAX_MESSAGE_CHARS = 2_000

_SYNTAX_EXC_NAMES = frozenset({"SyntaxError", "IndentationError", "TabError"})


# meiva:note
# The lines Python numbered: its tokenizer ends a line at `\n`, `\r\n` or `\r` only, while
# `str.splitlines` also splits at form feeds and Unicode separators inside a string literal.
def register_agent_source(code: str) -> None:
    linecache.cache[AGENT_CODE_FILENAME] = (
        len(code),
        None,
        io.StringIO(code, newline=None).readlines(),
        AGENT_CODE_FILENAME,
    )


# meiva:note
# Exception text as the UTF-8 output pipe and result envelope can carry it: a lone surrogate, which
# UTF-8 cannot encode, is written as its escape.
def _encodable(text: str) -> str:
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


def _bounded(text: str) -> str:
    text = _encodable(text)
    if len(text) <= MAX_TRACEBACK_CHARS:
        return text
    half = MAX_TRACEBACK_CHARS // 2
    omitted = len(text) - 2 * half
    return f"{text[:half]}\n[... {omitted:,} traceback chars omitted ...]\n{text[-half:]}"


# meiva:note
# The agent's own frames, rebuilt without columns: a column is what makes `format` draw a caret line.
def _agent_frames(stack: StackSummary) -> StackSummary:
    return StackSummary.from_list(
        [
            FrameSummary(frame.filename, frame.lineno, frame.name, line=frame.line)
            for frame in stack
            if frame.filename == AGENT_CODE_FILENAME
        ]
    )


# meiva:note
# Every exception the report shows (causes, contexts and group members) keeps only agent frames; the
# standard renderer then lays out the chain. A syntax error is located by its own file and line, so
# it shows no frames, and offset 0 is the column for which `format` draws no caret line. The walk is
# a loop because agent code can chain more exceptions than the interpreter can recurse.
def format_agent_traceback(exc: BaseException) -> str:
    root = TracebackException.from_exception(exc)
    pending = [root]
    while pending:
        level = pending.pop()
        if issubclass(level.exc_type, SyntaxError):
            level.offset = 0
        if level.exc_type.__name__ in _SYNTAX_EXC_NAMES:
            level.stack = StackSummary()
        else:
            level.stack = _agent_frames(level.stack)
        related = (level.__cause__, level.__context__, *(level.exceptions or ()))
        pending.extend(error for error in related if error is not None)
    return _bounded("".join(root.format()))


def format_full_traceback(exc: BaseException) -> str:
    return _bounded("".join(traceback.format_exception(exc)))


# meiva:note
# `str(exc)` runs the exception's own `__str__`, which may raise or return something else than text.
# `TracebackException` took the message with that in mind, and answers a placeholder for such a one.
def exception_message(exc: BaseException) -> str:
    return _encodable(str(TracebackException.from_exception(exc))[:_MAX_MESSAGE_CHARS])


__all__ = [
    "AGENT_CODE_FILENAME",
    "exception_message",
    "format_agent_traceback",
    "format_full_traceback",
    "register_agent_source",
]
