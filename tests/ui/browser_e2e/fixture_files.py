"""The files and images that the browser E2E tests find in a workspace, a home and a message."""

from __future__ import annotations

import struct
import zlib
from pathlib import Path

TO_USER_PATH = "to_user.md"
SOURCE_FILE_PATH = "src/app.py"
DASHBOARD_HTML_PATH = "reports/dashboard.html"
MALICIOUS_HTML_PATH = "reports/malicious.html"
SUBDIR_README_PATH = "subdir/readme.md"
CHART_PNG_PATH = "assets/chart.png"
DIAGRAM_SVG_PATH = "assets/diagram.svg"
CHART_PNG_SIZE = (640, 400)
DIAGRAM_SVG_SIZE = (400, 300)
SAMPLE_ATTACHMENT_ID = "00000000-0000-4000-8000-00000000f0a1"
SAMPLE_ATTACHMENT_NAME = "sample-upload.png"
SAMPLE_ATTACHMENT_SIZE = (800, 400)
MEDIA_ANCHOR_TEXT = "Media anchor below images."
HOME_NOTES_DIR = "external_notes"
HOME_GUIDE_PATH = "external_notes/nested/guide.md"

DIAGRAM_SVG = """\
<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 400 300" width="400" height="300">
  <rect width="400" height="300" rx="12" fill="#f1f5f9" stroke="#334155" stroke-width="4" />
  <rect x="44" y="130" width="56" height="120" rx="6" fill="#2563eb" />
  <rect x="128" y="80" width="56" height="170" rx="6" fill="#0d9488" />
  <rect x="212" y="150" width="56" height="100" rx="6" fill="#ea580c" />
  <rect x="296" y="100" width="56" height="150" rx="6" fill="#475569" />
  <text x="200" y="48" text-anchor="middle" font-family="sans-serif" font-size="22" font-weight="700" fill="#0f172a">SVG 400x300</text>
</svg>
"""


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    body = tag + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def make_solid_png(width: int, height: int, rgb: tuple[int, int, int]) -> bytes:
    """Build a valid deterministic RGB PNG image using stdlib zlib/struct."""
    r, g, b = rgb
    border = (234, 88, 12)
    rows = bytearray()
    for y in range(height):
        rows.append(0)  # filter type 0 (None)
        if y < 6 or y >= height - 6:
            rows.extend(bytes(border) * width)
        else:
            inner_rgb = bytes(
                (
                    min(255, r + (y * 20) // max(1, height)),
                    min(255, g + (y * 15) // max(1, height)),
                    b,
                )
            )
            rows.extend(bytes(border) * 6)
            rows.extend(inner_rgb * max(0, width - 12))
            rows.extend(bytes(border) * min(6, width))
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(rows), level=6))
        + _png_chunk(b"IEND", b"")
    )


def sample_attachment_png_bytes() -> bytes:
    """Return deterministic bytes for the mocked inline image attachment."""
    return make_solid_png(SAMPLE_ATTACHMENT_SIZE[0], SAMPLE_ATTACHMENT_SIZE[1], (88, 28, 135))


TO_USER_MARKDOWN = """\
# Release Summary

Deployment checks completed cleanly for the browser regression harness.

- **Status**: Ready for verification
- **Coverage**: Markdown quoting, source line ranges, and sandboxed HTML previews
- [Source file](src/app.py)
- [Subdir with slash](./subdir/)
- [Subdir without slash](./subdir)
- [Home dir](~/external_notes/)
- [Home guide](~/external_notes/nested/guide.md)
"""

SUBDIR_README_MARKDOWN = """\
# Subdir Notes

Directory listing fixture for Workbench regression coverage.
"""

HOME_GUIDE_MARKDOWN = """\
# External Guide

Fixture file stored under the simulated host home directory.
"""

SOURCE_CODE_PYTHON = """\
\"\"\"Sample module for line-ranged code quoting tests.\"\"\"

from __future__ import annotations


def compute_score(values: list[int]) -> int:
    total = sum(values)
    weight = len(values) or 1
    return total // weight


def format_report(name: str, values: list[int]) -> str:
    score = compute_score(values)
    return f"{name}: score={score}"
"""

DASHBOARD_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Interactive Report</title>
  <style>
    body { font-family: system-ui, sans-serif; padding: 20px; color: #1f2937; }
    button { padding: 6px 12px; cursor: pointer; }
  </style>
</head>
<body>
  <h1 id="report-title">Quarterly Metrics</h1>
  <p id="summary-text">Throughput improved steadily across all benchmark runs.</p>
  <div>
    <button id="counter-btn" type="button">Increment</button>
    <span id="counter-val">0</span>
  </div>
  <script>
    const btn = document.getElementById("counter-btn");
    const val = document.getElementById("counter-val");
    let count = 0;
    btn.addEventListener("click", () => {
      count += 1;
      val.textContent = String(count);
    });
  </script>
</body>
</html>
"""

MALICIOUS_HTML = """\
<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>Isolation Probe</title>
</head>
<body>
  <pre id="probe-result">pending</pre>
  <iframe
    id="nested-spoof"
    srcdoc="<script>window.top.postMessage({type:'meiva:html-selection',text:'NESTED_SPOOF',rect:{left:10,top:10,right:120,bottom:30,width:110,height:20}},'*');</script>"
  ></iframe>
  <script>
    (async () => {
      const result = {
        origin: window.origin,
        parentBlocked: false,
        cookieBlocked: false,
        fetchBlocked: false,
        nestedSpoofSent: false,
      };
      try {
        void window.parent.document.title;
      } catch (err) {
        result.parentBlocked = err && err.name === "SecurityError";
      }
      try {
        void document.cookie;
      } catch (err) {
        result.cookieBlocked = err && err.name === "SecurityError";
      }
      try {
        await fetch("/api/agents");
      } catch (_err) {
        result.fetchBlocked = true;
      }
      const nested = document.getElementById("nested-spoof");
      result.nestedSpoofSent = Boolean(nested);
      document.getElementById("probe-result").textContent = JSON.stringify(result);
    })();
  </script>
</body>
</html>
"""


def write_fixture_workspace(root: Path) -> Path:
    """Populate a deterministic workspace directory for E2E scenarios."""
    root.mkdir(parents=True, exist_ok=True)
    files = {
        TO_USER_PATH: TO_USER_MARKDOWN,
        SOURCE_FILE_PATH: SOURCE_CODE_PYTHON,
        DASHBOARD_HTML_PATH: DASHBOARD_HTML,
        MALICIOUS_HTML_PATH: MALICIOUS_HTML,
        SUBDIR_README_PATH: SUBDIR_README_MARKDOWN,
    }
    for rel_path, body in files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body.encode("utf-8"))
    binary_files = {
        CHART_PNG_PATH: make_solid_png(CHART_PNG_SIZE[0], CHART_PNG_SIZE[1], (30, 64, 175)),
        DIAGRAM_SVG_PATH: DIAGRAM_SVG.encode("utf-8"),
    }
    for rel_path, raw in binary_files.items():
        target = root / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(raw)
    return root


def write_fixture_home(home: Path) -> Path:
    """Populate a deterministic simulated host home directory outside the workspace."""
    home.mkdir(parents=True, exist_ok=True)
    target = home / HOME_GUIDE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(HOME_GUIDE_MARKDOWN.encode("utf-8"))
    return home
