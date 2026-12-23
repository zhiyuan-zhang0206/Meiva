from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from base.host.boundary.image_probe import image_dimensions, verified_image_dimensions


def _image(image_format: str, exif: bytes | Image.Exif = b"") -> bytes:
    stream = BytesIO()
    Image.new("RGB", (4, 2)).save(stream, image_format, exif=exif)
    return stream.getvalue()


def _both(data: bytes, mime: str, directory: Path) -> list[tuple[int, int] | None]:
    path = directory / "image"
    _ = path.write_bytes(data)
    return [verified_image_dimensions(data, expected_mime=mime), image_dimensions(path)]


@pytest.mark.parametrize("image_format", ["PNG", "WEBP"])
def test_an_image_with_a_broken_exif_block_is_not_valid(tmp_path: Path, image_format: str) -> None:
    data = _image(image_format, b"Exif\0\0not a TIFF header")
    assert _both(data, f"image/{image_format.lower()}", tmp_path) == [None, None]


@pytest.mark.parametrize("image_format", ["PNG", "WEBP", "JPEG"])
def test_a_valid_image_has_the_size_it_is_shown_at(tmp_path: Path, image_format: str) -> None:
    mime = f"image/{image_format.lower()}"
    assert _both(_image(image_format), mime, tmp_path) == [(4, 2), (4, 2)]
    turned = Image.Exif()
    turned[274] = 6
    assert _both(_image(image_format, turned), mime, tmp_path) == [(2, 4), (2, 4)]


def test_an_image_of_another_type_than_expected_is_not_valid() -> None:
    assert verified_image_dimensions(_image("PNG"), expected_mime="image/webp") is None
