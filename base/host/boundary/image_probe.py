"""Pillow-backed image metadata validation."""

from io import BytesIO
from pathlib import Path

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
# the file cannot be opened as an image; attach packing, upload delivery and `meiva.understand`
# read image dimensions here.
def image_dimensions(path: Path) -> tuple[int, int] | None:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(path) as image:
            width, height = image.size
            orientation = image.getexif().get(_EXIF_ORIENTATION_TAG)
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError):
        return None
    return _oriented_size(width, height, orientation)


def verified_image_dimensions(
    data: bytes, *, expected_mime: str | None = None
) -> tuple[int, int] | None:
    from PIL import Image, UnidentifiedImageError

    try:
        with Image.open(BytesIO(data)) as image:
            if expected_mime is not None and image.get_format_mimetype() != expected_mime:
                return None
            width, height = image.size
            orientation = image.getexif().get(_EXIF_ORIENTATION_TAG)
    except (Image.DecompressionBombError, OSError, UnidentifiedImageError, ValueError):
        return None
    return _oriented_size(width, height, orientation)
