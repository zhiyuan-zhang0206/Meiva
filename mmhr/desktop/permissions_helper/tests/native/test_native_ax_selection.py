from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

from base.host.proc import run_bounded

from ..support import between, helper_source


@pytest.mark.skipif(
    sys.platform != "darwin" or shutil.which("swift") is None, reason="needs Swift on macOS"
)
def test_native_selection_literal_utf16_ranges(tmp_path: Path) -> None:
    body = between(
        helper_source("Accessibility.swift"),
        "private func axSelectionRange(",
        "private let axActionTable:",
    )
    cases = (Path(__file__).parent.parent / "fixtures" / "ax_selection_cases.swift").read_text()
    program = tmp_path / "selection.swift"
    program.write_text(
        "import Foundation\nimport CoreFoundation\nenum OpError: Error { case bad(String) }\n"
        + body
        + cases
    )
    result = run_bounded(["swift", str(program)], timeout=60, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
