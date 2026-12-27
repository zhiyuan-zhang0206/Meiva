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
_SVG_TAG_RE = re.compile(rb"<svg\b([^>]*)>", re.IGNORECASE | re.DOTALL)
_SVG_COMMENT_RE = re.compile(rb"<!--.*?-->", re.DOTALL)
_SVG_ATTR_RE = re.compile(
    r"""([a-zA-Z_:][a-zA-Z0-9_.:-]*)\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.DOTALL,
)
_SVG_LENGTH_RE = re.compile(r"^\s*([0-9]+(?:\.[0-9]+)?|\.[0-9]+)\s*(px|pt|pc|in|cm|mm)?\s*$", re.I)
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
    px = value * scale
    return px if math.isfinite(px) and px > 0 else None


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
    vb_w, vb_h = nums[2], nums[3]
    if vb_w <= 0 or vb_h <= 0:
        return None
    return (vb_w, vb_h)


def svg_dimensions(source: Path | bytes) -> tuple[int, int] | None:
    """Parse intrinsic `(width, height)` pixels from the leading `<svg>` tag without XML parsing.

    Reads at most 64 KiB, rejects entity declarations, and never invokes an XML/DTD parser.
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
    cleaned = _SVG_COMMENT_RE.sub(b" ", header)
    match = _SVG_TAG_RE.search(cleaned)
    if match is None:
        return None
    attrs_raw = match.group(1).decode("utf-8", errors="ignore")
    attrs: dict[str, str] = {}
    for attr_match in _SVG_ATTR_RE.finditer(attrs_raw):
        key = attr_match.group(1).lower()
        val = attr_match.group(2) if attr_match.group(2) is not None else attr_match.group(3)
        attrs[key] = val
    width_px = _parse_svg_length_px(attrs.get("width"))
    height_px = _parse_svg_length_px(attrs.get("height"))
    if width_px is not None and height_px is not None:
        return (max(1, round(width_px)), max(1, round(height_px)))
    vb = _parse_svg_viewbox(attrs.get("viewbox"))
    if vb is not None:
        return (max(1, round(vb[0])), max(1, round(vb[1])))
    return None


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
