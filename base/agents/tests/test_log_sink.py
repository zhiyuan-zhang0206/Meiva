"""The stdlib intercept handler never propagates a failure into the logger's caller."""

from __future__ import annotations

import pytest


def test_stdlib_intercept_emit_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """`StdlibInterceptHandler.emit` must never propagate (audit 2026-08-08 +
    #1862): stdlib `Handler.handle` has no try/except around emit, so a
    formatting TypeError inside a log call (im_bridge's `%d`-with-str-args
    SSE reconnect crash) or a shallow call stack (`sys._getframe(6)`
    ValueError) would otherwise kill the logger's caller."""
    import logging

    from base.log import StdlibInterceptHandler

    handler = StdlibInterceptHandler()
    seen: list[logging.LogRecord] = []
    handler.handleError = seen.append  # type: ignore[method-assign]

    # getMessage raises TypeError (%d with a str argument).
    bad = logging.LogRecord("x", logging.WARNING, "path.py", 1, "%d", ("str",), None)
    handler.emit(bad)
    assert seen == [bad], "handleError not called for a formatting-failure record"

    # Shallow call stack: sys._getframe(6) raises ValueError (handled).
    seen.clear()
    good = logging.LogRecord("x", logging.WARNING, "path.py", 1, "fine", (), None)
    handler.emit(good)
    assert seen == [], "a healthy record must not hit handleError"
