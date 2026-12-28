"""Pillow-backed image metadata validation plus safe bounded SVG dimension probing."""

import logging
import math
import re
from io import BytesIO
from pathlib import Path

_log = logging.getLogger(__name__)
_EXIF_ORIENTATION_TAG = 274
_EXIF_TRANSPOSE_ORIENTATIONS = frozenset({5, 6, 7, 8})
_SVG_PROBE_BYTES = 65_536
_MAX_SVG_DIMENSION_PX = 65_536
# Both patterns read untrusted text, so neither may look at a character again and again: a repeat
# gives nothing back (`*+`), and an attribute is tried only where a run of name characters begins.
_SVG_ATTR_RE = re.compile(
    r"""(?<![a-zA-Z0-9_.:-])[0-9.-]*+([a-zA-Z_:][a-zA-Z0-9_.:-]*+)\s*+=\s*+(?:"([^"]*)"|'([^']*)')"""
)
_SVG_LENGTH_RE = re.compile(
    r"^\s*+([0-9]++(?:\.[0-9]++)?|\.[0-9]++)\s*+(px|pt|pc|in|cm|mm)?\s*+$", re.I
)
_SVG_UNIT_TO_PX: dict[str, float] = {
    "": 1.0,
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
}


def _oriented_size(width: int, height: int, orientation: object) -> tuple[int, int] | None:
    if width <= 0 or height <= 0:
        return None
    if isinstance(orientation, int) and orientation in _EXIF_TRANSPOSE_ORIENTATIONS:
        return (height, width)
    return (width, height)


def _bounded_svg_px(value: float) -> float | None:
    return value if math.isfinite(value) and 0 < value <= _MAX_SVG_DIMENSION_PX else None


def _parse_svg_length_px(raw: str | None) -> float | None:
    if not raw:
        return None
    match = _SVG_LENGTH_RE.match(raw)
    if match is None:
        return None
    value = float(match.group(1))
    unit = (match.group(2) or "").lower()
    scale = _SVG_UNIT_TO_PX.get(unit)
    if scale is None:
        return None
    return _bounded_svg_px(value * scale)


def _is_explicit_invalid_svg_length(raw: str | None) -> bool:
    if raw is None:
        return False
    stripped = raw.strip()
    if not stripped or stripped.endswith("%") or stripped.lower() == "auto":
        return False
    return _parse_svg_length_px(stripped) is None


def _parse_svg_viewbox(raw: str | None) -> tuple[float, float] | None:
    if not raw:
        return None
    parts = [part for part in re.split(r"[\s,]+", raw.strip()) if part]
    if len(parts) != 4:
        return None
    try:
        nums = [float(part) for part in parts]
    except ValueError:
        return None
    if not all(math.isfinite(n) for n in nums):
        return None
    vb_w, vb_h = _bounded_svg_px(nums[2]), _bounded_svg_px(nums[3])
    if vb_w is None or vb_h is None:
        return None
    return (vb_w, vb_h)


def _skip_svg_doctype(header: bytes, pos: int) -> int | None:
    """Skip a `<!DOCTYPE ...>` declaration linearly, respecting quotes and `[...]` subsets."""
    n = len(header)
    i = pos + 9
    quote = 0
    bracket_depth = 0
    while i < n:
        byte = header[i]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in (0x22, 0x27):  # " or '
            quote = byte
        elif byte == 0x5B:  # [
            bracket_depth += 1
        elif byte == 0x5D:  # ]
            bracket_depth = max(0, bracket_depth - 1)
        elif byte == 0x3E and bracket_depth == 0:  # >
            return i + 1
        i += 1
    return None


def _skip_svg_prolog(header: bytes) -> int | None:
    """Skip optional BOM, ASCII whitespace, PIs, comments, and DOCTYPE in O(N) time."""
    n = len(header)
    pos = 3 if header.startswith(b"\xef\xbb\xbf") else 0
    while pos < n:
        while pos < n and header[pos] in b" \t\r\n":
            pos += 1
        if pos >= n:
            return None
        if header.startswith(b"<?", pos):
            end = header.find(b"?>", pos + 2)
            if end == -1:
                return None
            pos = end + 2
        elif header.startswith(b"<!--", pos):
            end = header.find(b"-->", pos + 4)
            if end == -1:
                return None
            pos = end + 3
        elif header[pos : pos + 9].lower() == b"<!doctype":
            skipped = _skip_svg_doctype(header, pos)
            if skipped is None:
                return None
            pos = skipped
        else:
            return pos
    return None


def _extract_root_svg_attrs(header: bytes) -> str | None:
    """Return raw attribute text of a root `<svg ...>` tag, respecting quoted `>`."""
    pos = _skip_svg_prolog(header)
    if pos is None or header[pos : pos + 4].lower() != b"<svg":
        return None
    n = len(header)
    attr_start = pos + 4
    if attr_start >= n or header[attr_start] not in b" \t\r\n>/":
        return None
    quote = 0
    i = attr_start
    while i < n:
        byte = header[i]
        if quote:
            if byte == quote:
                quote = 0
        elif byte in (0x22, 0x27):
            quote = byte
        elif byte == 0x3E:  # >
            return header[attr_start:i].decode("utf-8", errors="ignore")
        i += 1
    return None


def _resolve_svg_dims(attrs: dict[str, str]) -> tuple[int, int] | None:
    raw_w, raw_h = attrs.get("width"), attrs.get("height")
    if _is_explicit_invalid_svg_length(raw_w) or _is_explicit_invalid_svg_length(raw_h):
        return None
    width_px = _parse_svg_length_px(raw_w)
    height_px = _parse_svg_length_px(raw_h)
    if width_px is not None and height_px is not None:
        return (max(1, round(width_px)), max(1, round(height_px)))
    vb = _parse_svg_viewbox(attrs.get("viewbox"))
    if vb is None:
        return None
    if width_px is not None:
        derived_h = _bounded_svg_px(width_px * (vb[1] / vb[0]))
        return None if derived_h is None else (max(1, round(width_px)), max(1, round(derived_h)))
    if height_px is not None:
        derived_w = _bounded_svg_px(height_px * (vb[0] / vb[1]))
        return None if derived_w is None else (max(1, round(derived_w)), max(1, round(height_px)))
    return (max(1, round(vb[0])), max(1, round(vb[1])))


def svg_dimensions(source: Path | bytes) -> tuple[int, int] | None:
    """Parse intrinsic `(width, height)` pixels from a root `<svg>` tag in O(N) time.

    Reads at most 64 KiB, rejects entity declarations and HTML polyglots, enforces a
    pixel upper bound, and never invokes an XML/DTD parser.
    """
    if isinstance(source, Path):
        try:
            with source.open("rb") as handle:
                header = handle.read(_SVG_PROBE_BYTES)
        except OSError:
            return None
    else:
        header = source[:_SVG_PROBE_BYTES]
    if not header or b"<!entity" in header.lower():
        return None
    attrs_raw = _extract_root_svg_attrs(header)
    if attrs_raw is None:
        return None
    attrs: dict[str, str] = {}
    for attr_match in _SVG_ATTR_RE.finditer(attrs_raw):
        key = attr_match.group(1).lower()
        val = attr_match.group(2) if attr_match.group(2) is not None else attr_match.group(3)
        attrs[key] = val
    return _resolve_svg_dims(attrs)


# meiva:note
# Read only image metadata (`(width, height)` in pixels, EXIF-orientation adjusted), or None when
# the source is not a valid image; attach packing, upload delivery, markdown image slot probing
# and `meiva.understand` read image dimensions here.
def image_dimensions(path: Path) -> tuple[int, int] | None:
    if path.suffix.lower() == ".svg":
        return svg_dimensions(path)
    return _dimensions(path)


def verified_image_dimensions(
    data: bytes, *, expected_mime: str | None = None
) -> tuple[int, int] | None:
    if expected_mime == "image/svg+xml":
        return svg_dimensions(data)
    return _dimensions(BytesIO(data), expected_mime)


def _dimensions(source: Path | BytesIO, expected_mime: str | None = None) -> tuple[int, int] | None:
    from PIL import Image

    try:
        with Image.open(source) as image:
            if expected_mime is not None and image.get_format_mimetype() != expected_mime:
                return None
            width, height = image.size
            orientation = image.getexif().get(_EXIF_ORIENTATION_TAG)
    except MemoryError:
        raise
    except OSError:  # unreadable, or no image at all
        return None
    # The bytes are untrusted and the decoders name no closed set of errors: a broken EXIF block
    # raises `SyntaxError`, for one. Whatever they raise says that this is not a valid image.
    except Exception:
        _log.warning("An image could not be decoded, so it counts as invalid", exc_info=True)
        return None
    return _oriented_size(width, height, orientation)
