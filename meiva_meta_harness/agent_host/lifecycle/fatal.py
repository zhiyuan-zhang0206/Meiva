"""The one line a Host leaves on stderr when an error ends it."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TypeGuard

from pydantic import ValidationError

__all__ = ["fatal_reason", "report_fatal"]

_log = logging.getLogger(__name__)
_REASON_LIMIT = 600  # a few terminal lines; the log holds the rest


def _is_group(error: BaseException) -> TypeGuard[BaseExceptionGroup[BaseException]]:
    return isinstance(error, BaseExceptionGroup)


def _message(error: BaseException) -> str:
    if _is_group(error):
        return "; ".join(dict.fromkeys(_message(inner) for inner in error.exceptions))
    if isinstance(error, ValidationError):
        # Its own text quotes the refused input, which can be a misplaced secret.
        return "; ".join(
            ": ".join(filter(None, (".".join(map(str, item["loc"])), item["msg"])))
            for item in error.errors(include_input=False, include_url=False, include_context=False)
        )
    text = str(error)
    if text and isinstance(error, (ValueError, RuntimeError, OSError)):
        return text
    return f"{type(error).__name__}: {text}" if text else type(error).__name__


def fatal_reason(error: BaseException) -> str:
    """Why the Host ended, on one line, without any refused input."""
    notes: list[str] = getattr(error, "__notes__", [])
    text = " ".join(" ".join((_message(error), *notes)).split())
    return text if len(text) <= _REASON_LIMIT else f"{text[:_REASON_LIMIT]}..."


# meiva:note
# Every error that ends a Host passes here once, whether it came before or while serving. The
# traceback goes to the Host's log. A person who started the Host in a terminal does not see that
# log, so stderr gets the reason and where to read on.
def report_fatal(error: BaseException, log_file: Path | None) -> None:
    """Log what ended the Host and say it on stderr. `log_file` is None until the log is open."""
    details = ""
    if log_file is not None:
        _log.error("Agent Host failed", exc_info=error)
        details = f" Details: {log_file}"
    print(  # noqa: T201 — the terminal is the reader
        f"Agent Host stopped: {fatal_reason(error).rstrip('.')}. Fix this, then start it again."
        f"{details}",
        file=sys.stderr,
        flush=True,
    )
