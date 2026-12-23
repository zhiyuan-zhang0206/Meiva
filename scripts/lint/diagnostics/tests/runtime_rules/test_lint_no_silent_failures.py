"""`scripts/lint/no_silent_failures.py` — no broad handler swallows a failure unreported.

A broad `except` / `suppress(Exception)` that neither re-raises nor reports makes the
failure of its body indistinguishable from success. These cases pin what the lint flags
(each swallowing shape, including debug-only logging) and what it leaves alone: narrow
handlers, handlers that raise, log at WARNING+, emit, write to stderr or hand the
exception on, and the explicit reasoned marker.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts.lint.diagnostics import no_silent_failures as _lint


def _lines(src: str) -> list[int]:
    return [lineno for lineno, _ in _lint.violations_in_source(src)]


@pytest.mark.parametrize(
    "src",
    [
        "import contextlib\nwith contextlib.suppress(Exception):\n    f()\n",
        "try:\n    f()\nexcept Exception:\n    pass\n",
        # Below WARNING is not a report: no production sink keeps it.
        'try:\n    f()\nexcept Exception as e:\n    logger.debug("x {}", e)\n',
        # The marker needs a reason.
        "try:\n    f()\nexcept Exception:  # silent-ok:\n    pass\n",
    ],
)
def test_silent_broad_handler_is_flagged(src: str) -> None:
    assert _lines(src), src


@pytest.mark.parametrize(
    "src",
    [
        "try:\n    f()\nexcept FileNotFoundError:\n    pass\n",
        "try:\n    f()\nexcept Exception:\n    raise\n",
        'try:\n    f()\nexcept Exception:\n    logger.warning("x")\n',
        # The exception is handed on: an error result, a failure list, a future.
        "try:\n    f()\nexcept Exception as e:\n    return {'error': str(e)}\n",
        "try:\n    f()\nexcept Exception:  # silent-ok: the log sink's own failure path\n    pass\n",
    ],
)
def test_reported_or_narrow_handler_is_clean(src: str) -> None:
    assert _lines(src) == [], src


def test_syntax_error_is_reported_not_skipped() -> None:
    assert _lines("def (:\n")


def test_cli_exit_codes(tmp_path: Path) -> None:
    repo = Path(__file__).resolve().parents[5]
    bad = tmp_path / "bad.py"
    bad.write_text("try:\n    f()\nexcept Exception:\n    pass\n")
    good = tmp_path / "good.py"
    good.write_text("try:\n    f()\nexcept OSError:\n    pass\n")
    script = repo / "scripts" / "lint" / "diagnostics" / "no_silent_failures.py"

    failed = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and the lint script
        [sys.executable, str(script), str(bad)], capture_output=True, text=True, check=False
    )
    assert failed.returncode == 1
    assert "bad.py:3:" in failed.stdout

    passed = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and the lint script
        [sys.executable, str(script), str(good)], capture_output=True, text=True, check=False
    )
    assert passed.returncode == 0

    missing = subprocess.run(  # noqa: S603 - fixed argv: this interpreter and the lint script
        [sys.executable, str(script), str(tmp_path / "nope.py")],
        capture_output=True,
        text=True,
        check=False,
    )
    assert missing.returncode == 1
    assert "not found" in missing.stderr
