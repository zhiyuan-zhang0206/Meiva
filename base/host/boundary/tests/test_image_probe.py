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


@pytest.mark.parametrize("image_format", ["PNG", "JPEG"])
def test_a_valid_image_has_the_size_it_is_shown_at(tmp_path: Path, image_format: str) -> None:
    mime = f"image/{image_format.lower()}"
    assert _both(_image(image_format), mime, tmp_path) == [(4, 2), (4, 2)]
    turned = Image.Exif()
    turned[274] = 6
    assert _both(_image(image_format, turned), mime, tmp_path) == [(2, 4), (2, 4)]


def test_an_image_of_another_type_than_expected_is_not_valid() -> None:
    assert verified_image_dimensions(_image("PNG"), expected_mime="image/webp") is None


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (b'<svg xmlns="http://www.w3.org/2000/svg" width="400" height="300"></svg>', (400, 300)),
        (b'<svg xmlns="http://www.w3.org/2000/svg" width="75pt" height="150pt"></svg>', (100, 200)),
        (
            b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%" viewBox="0 0 640 360"></svg>',
            (640, 360),
        ),
        (b'<!-- leading comment --><svg viewBox="0, 0, 512.4, 255.6"></svg>', (512, 256)),
        (b'<svg xmlns="http://www.w3.org/2000/svg" width="100%" height="100%"></svg>', None),
        (b'<svg viewBox="0 0 0 100"></svg>', None),
        (b'<svg viewBox="0 0 -10 100"></svg>', None),
        (b"not an svg file", None),
        (
            b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]><svg width="10" height="10"></svg>',
            None,
        ),
    ],
)
def test_svg_dimensions_handles_viewbox_units_invalid_and_xxe(
    tmp_path: Path, content: bytes, expected: tuple[int, int] | None
) -> None:
    svg_path = tmp_path / "chart.svg"
    _ = svg_path.write_bytes(content)
    assert image_dimensions(svg_path) == expected
    assert verified_image_dimensions(content, expected_mime="image/svg+xml") == expected


def test_svg_dimensions_reads_header_from_large_svg(tmp_path: Path) -> None:
    svg_path = tmp_path / "big.svg"
    body = b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 800 600">' + (b" " * 100_000)
    _ = svg_path.write_bytes(body + b"</svg>")
    assert image_dimensions(svg_path) == (800, 600)


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        (
            b'\xef\xbb\xbf<?xml version="1.0"?><svg width="400" viewBox="0 0 800 600"></svg>',
            (400, 300),
        ),
        (b'<svg height="300" viewBox="0 0 800 600"></svg>', (400, 300)),
        (b'<svg aria-label="A -> B" width="400" height="300"></svg>', (400, 300)),
        (b'<!DOCTYPE svg [<!-- nested -->]><svg width="120" height="60"></svg>', (120, 60)),
        (b'<html><body><svg width="400" height="300"></svg></body></html>', None),
        (b'<svg width="1e20" height="300"></svg>', None),
        (b'<svg width="999999" height="300"></svg>', None),
        (b'<svg width="100" height="300" viewBox="0 0 1e20 600"></svg>', (100, 300)),
        (b'<svg width="1e20" viewBox="0 0 800 600"></svg>', None),
        (b'<svg width="100" viewBox="0 0 1 1000"></svg>', None),
        (b'<!-- unclosed <svg width="100" height="100"></svg>', None),
        (b'<svgviewBox="0 0 100 100"></svgviewBox>', None),
    ],
)
def test_svg_dimensions_handles_polyglots_quoted_gt_single_axis_and_bounds(
    content: bytes, expected: tuple[int, int] | None
) -> None:
    assert verified_image_dimensions(content, expected_mime="image/svg+xml") == expected


def test_svg_dimensions_scans_adversarial_comments_in_linear_time() -> None:
    import time

    payload = b"<!--" * 16_384
    started = time.perf_counter()
    assert verified_image_dimensions(payload, expected_mime="image/svg+xml") is None
    elapsed_ms = (time.perf_counter() - started) * 1000
    assert elapsed_ms < 50, f"SVG probe took {elapsed_ms:.1f}ms (expected < 50ms)"
