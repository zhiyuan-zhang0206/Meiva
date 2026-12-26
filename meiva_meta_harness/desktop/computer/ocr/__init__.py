"""Screen-text OCR for the computer-use daemon.

`snapshot(include_ocr=true)` returns recognized text with physical-pixel
bounding boxes — the same coordinate space as click, so a caller clicks
exactly where it read a word.

Recognition runs in a tiny Swift binary compiled on demand from
`ocr.swift`: Vision's
VNRecognizeTextRequest with zh-Hans + en, emitting TSV lines
`text\tx\ty\tw\th` in physical pixels, top-left origin. The binary lives
under $MEIVA_HOME/logs/computer/ocr-bin/ and is rebuilt whenever the source is
newer (swiftc is not invoked per call).

OCR reads a PNG file and needs no TCC grant: the screen-recording
authorization already lives in the permissions helper, which produced the
PNG. Failure is soft by design — snapshot stays usable without text
recognition (the daemon surfaces `ocr: []` + `ocr_error` and carries on).

Both runs (the swiftc build and the recognition itself) go through
`base.host.env.lifecycle.run_bounded`: on timeout the whole process tree dies and the
post-kill drain is bounded too, so no OCR failure can hold the daemon's
event loop (a wedged Vision run); the failure still surfaces as
OcrError.
"""

from __future__ import annotations

import subprocess
import threading
from pathlib import Path
from typing import TypedDict

from base.host.boundary.process import stderr_text, stdout_text
from base.host.env.lifecycle import child_environment, run_bounded
from base.host.env.process_lifecycle import ProcessKind
from base.paths import logs_path


# meiva:note
# One recognized text box in physical pixels (top-left origin), the coordinate space of the click tool.
class OcrItem(TypedDict):
    text: str
    x: float
    y: float
    w: float
    h: float


# meiva:note
# The last OCR result the daemon keeps for `find_text(snapshot_fresh=false)`, and the capture
# scale `find_text` measured when it refreshed it.
class OcrCache(TypedDict, total=False):
    items: list[OcrItem]
    scale: float


SOURCE = Path(__file__).with_name("ocr.swift")
# Concurrent captures share one on-demand executable. Only its build is exclusive.
_BUILD_LOCK = threading.Lock()
# A 4K full-screen run takes ~0.5-2s; 30s is generous but bounded.
_OCR_TIMEOUT_S = 30.0


class OcrError(Exception):
    """OCR could not run or produced no parseable output."""


def bin_path(home: Path) -> Path:
    """Where the compiled OCR binary lives, under this home's logs dir."""
    return logs_path(home) / "computer" / "ocr-bin" / "ocr"


def _binary(
    *, binary: Path | None = None, source: Path = SOURCE, swiftc: str | None, home: Path
) -> Path:
    """The compiled OCR binary, built on demand (source-newer check)."""
    resolved = bin_path(home) if binary is None else binary
    if not resolved.exists() or source.stat().st_mtime > resolved.stat().st_mtime:
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if not swiftc:
            raise OcrError("swiftc not found on PATH — cannot build the OCR helper")
        built = run_bounded(
            ProcessKind.TOOL,
            [swiftc, "-o", str(resolved), str(source)],
            120,
            env=child_environment(ProcessKind.TOOL),
            capture_output=True,
            text=True,
        )
        if built.returncode != 0:
            raise OcrError(f"swiftc failed: {stderr_text(built).strip()[:300]}")
    return resolved


def ocr_image(
    path: str | Path,
    *,
    binary: Path | None = None,
    source: Path = SOURCE,
    swiftc: str | None,
    timeout: float = _OCR_TIMEOUT_S,
    home: Path,
) -> list[OcrItem]:
    """Recognize text in a PNG and return items with physical-pixel boxes.

    Each item is {"text", "x", "y", "w", "h"} in the same coordinate space
    as the daemon's click tool (top-left origin). Raises OcrError when the
    binary cannot build, the run fails, or the output is unparseable — the
    daemon degrades a failed OCR to `ocr: []` + `ocr_error`, never failing
    the snapshot itself.
    """
    with _BUILD_LOCK:
        compiled = _binary(binary=binary, source=source, swiftc=swiftc, home=home)
    try:
        ran = run_bounded(
            ProcessKind.TOOL,
            [str(compiled), str(path)],
            timeout,
            capture_output=True,
            text=True,
            env=child_environment(ProcessKind.TOOL),
        )
    except (subprocess.TimeoutExpired, OSError) as e:
        raise OcrError(f"ocr run failed: {e}") from e
    if ran.returncode != 0:
        raise OcrError(f"ocr exited {ran.returncode}: {stderr_text(ran).strip()[:300]}")
    items: list[OcrItem] = []
    for line in stdout_text(ran).splitlines():
        parts = line.split("\t")
        if len(parts) >= 5:
            try:
                items.append(
                    {
                        "text": parts[0].strip(),
                        "x": float(parts[1]),
                        "y": float(parts[2]),
                        "w": float(parts[3]),
                        "h": float(parts[4]),
                    }
                )
            except ValueError:
                continue
    return items
