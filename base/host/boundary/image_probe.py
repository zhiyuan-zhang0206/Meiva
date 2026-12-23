"""Pillow-backed image metadata validation."""

import logging
from io import BytesIO
from pathlib import Path

_log = logging.getLogger(__name__)
_EXIF_ORIENTATION_TAG = 274
_EXIF_TRANSPOSE_ORIENTATIONS = frozenset({5, 6, 7, 8})


def _oriented_size(width: int, height: int, orientation: object) -> tuple[int, int] | None:
    if width <= 0 or height <= 0:
        return None
    if isinstance(orientation, int) and orientation in _EXIF_TRANSPOSE_ORIENTATIONS:
        return (height, width)
    return (width, height)


# meiva:note
# Read only image metadata (`(width, height)` in pixels, EXIF-orientation adjusted), or None when
# the source is not a valid image; attach packing, upload delivery and `meiva.understand`
# read image dimensions here.
def image_dimensions(path: Path) -> tuple[int, int] | None:
    return _dimensions(path)


def verified_image_dimensions(
    data: bytes, *, expected_mime: str | None = None
) -> tuple[int, int] | None:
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
