"""A downscaled JPEG of a saved capture, and the frame that maps its pixels back to the screen.

A model reads coordinates off the image it receives. Claude shrinks an image over its size limits
before reading it, and the coordinates then belong to an image the caller never saw. The size
chosen here stays within those limits, and one scale holds for both axes, so the returned
`CaptureFrame` alone converts a pixel of the JPEG into a screen point.
"""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from math import ceil
from pathlib import Path

from PIL import Image

from .errors import ComputerUseError
from .targets import CaptureFrame

# Claude's documented limits (platform.claude.com, "Vision"): it reads an image in 28x28 px
# patches and downscales one over its tier's long edge or patch count.
_PATCH = 28
_STANDARD = 1568  # the standard tier's limit, for the long edge in px and for the patch count
_HIGH_RES_PATCHES = 4784  # the high-resolution tier, whose long edge is MAX_EDGE
MIN_EDGE = 256  # below this, window text is no longer legible
MAX_EDGE = 2576
DEFAULT_EDGE = _STANDARD
_JPEG_QUALITY = 80  # random noise, the worst case, stays under 2.5 MiB at the largest size
_MAX_BYTES = 3 * 1024 * 1024  # base64 stays under the 5 MB one image may take on Amazon Bedrock


def _fit(width: int, height: int, max_edge: int) -> tuple[int, int]:
    """The largest size within `max_edge` that no Claude model of that tier resizes again."""
    limit = _STANDARD if max_edge <= _STANDARD else _HIGH_RES_PATCHES
    long = max(width, height)
    for edge in range(min(long, max_edge), 0, -1):
        w, h = width * edge // long, height * edge // long
        if min(w, h) < 1:
            break
        if ceil(w / _PATCH) * ceil(h / _PATCH) <= limit:
            return w, h
    raise ComputerUseError(
        f"a {width}x{height} px capture is too thin for inline_image: "
        "capture again without it and open the PNG at path"
    )


def inline_frame(base: CaptureFrame, max_edge: int) -> CaptureFrame:
    """The frame of `base`'s capture once it is downscaled to at most `max_edge` px."""
    w, h = _fit(base.width, base.height, max_edge)
    ratio = max(w, h) / max(base.width, base.height)
    return replace(base, scale=base.scale * ratio, width=w, height=h)


def inline_jpeg(path: Path, width: int, height: int) -> bytes:
    """The capture at `path` as a `width` x `height` JPEG, the size `inline_frame` chose."""
    try:
        with Image.open(path) as image:
            long, edge = max(image.size), max(width, height)
            # The source area these pixels cover at one scale. The short side was rounded down, so
            # stretching the whole capture over it would need a second scale.
            box = (
                0.0,
                0.0,
                min(float(image.width), width * long / edge),
                min(float(image.height), height * long / edge),
            )
            small = image.convert("RGB").resize((width, height), Image.Resampling.LANCZOS, box=box)
    except SyntaxError as exc:  # how Pillow reports a damaged PNG chunk
        raise ComputerUseError(f"captured file {path} is not a readable image: {exc}") from exc
    out = BytesIO()
    small.save(out, "JPEG", quality=_JPEG_QUALITY)
    if out.tell() > _MAX_BYTES:
        raise ComputerUseError("the inline image is over 3 MiB: use a smaller max_edge")
    return out.getvalue()
