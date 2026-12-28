"""The inline JPEG and the frame returned beside it agree about every pixel."""

from __future__ import annotations

import random
from array import array
from io import BytesIO
from math import ceil
from pathlib import Path

import pytest
from PIL import Image

from ..errors import ComputerUseError
from ..inline_image import DEFAULT_EDGE, MAX_EDGE, MIN_EDGE, inline_frame, inline_jpeg
from ..targets import CaptureFrame, CoordinateSpace, WindowTarget


def _capture(
    width: int, height: int, *, scale: float = 2.0, x: float = 0, y: float = 0
) -> CaptureFrame:
    return CaptureFrame(CoordinateSpace.REGION_PIXELS, x, y, scale, width, height)


def _patches(width: int, height: int) -> int:
    return ceil(width / 28) * ceil(height / 28)


@pytest.mark.parametrize(
    ("capture", "default", "patches", "largest"),
    [
        ((3024, 1964), (1372, 891), 1568, (2380, 1545)),
        ((3456, 2234), (1372, 886), 1568, (2383, 1540)),
        ((3840, 2160), (1456, 819), 1560, (2576, 1449)),
        ((2880, 2880), (1092, 1092), 1521, (1932, 1932)),
    ],
)
def test_display_sizes_fit_the_limits_of_each_model_tier(
    capture: tuple[int, int],
    default: tuple[int, int],
    patches: int,
    largest: tuple[int, int],
) -> None:
    small = inline_frame(_capture(*capture), DEFAULT_EDGE)
    assert (small.width, small.height) == default
    assert max(default) <= 1568 and _patches(*default) == patches <= 1568
    large = inline_frame(_capture(*capture), MAX_EDGE)
    assert (large.width, large.height) == largest
    assert max(largest) <= 2576 and _patches(*largest) <= 4784


def test_random_captures_keep_one_scale_for_both_axes() -> None:
    rng = random.Random(28)  # noqa: S311
    worst = 0.0
    for _ in range(20_000):
        width, height = rng.randint(40, 6000), rng.randint(40, 6000)
        backing = rng.choice((1.0, 1.5, 2.0, 3.0))
        x, y = rng.randint(-6000, 6000), rng.randint(-6000, 6000)
        capture = _capture(width, height, scale=backing, x=x, y=y)
        inline = inline_frame(capture, rng.randint(MIN_EDGE, MAX_EDGE))
        long, edge = max(width, height), max(inline.width, inline.height)

        assert edge <= long, "a capture is never enlarged"
        # In exact integers: the source area stays inside the capture, and what it leaves out
        # is less than one inline pixel.
        for source, target in ((width, inline.width), (height, inline.height)):
            assert 0 <= source * edge - target * long < long

        px, py = rng.uniform(0, inline.width - 1), rng.uniform(0, inline.height - 1)
        gx, gy = inline.global_point(px, py)
        worst = max(
            worst,
            abs(gx - (x + px * long / edge / backing)),
            abs(gy - (y + py * long / edge / backing)),
        )
    assert worst < 1e-9


@pytest.mark.parametrize("size", [(1, 1), (100, 200), (800, 600), (1092, 1092)])
def test_a_capture_within_the_limits_keeps_its_pixels(size: tuple[int, int]) -> None:
    capture = _capture(*size)
    assert inline_frame(capture, DEFAULT_EDGE) == capture


def test_a_window_frame_keeps_its_identity_and_origin() -> None:
    target = WindowTarget(77, 42)
    window = CaptureFrame(CoordinateSpace.WINDOW_PIXELS, -30, 40, 2.0, 3200, 1600, target)
    assert inline_frame(window, 800) == CaptureFrame(
        CoordinateSpace.WINDOW_PIXELS, -30, 40, 0.5, 800, 400, target
    )


@pytest.mark.parametrize("size", [(5000, 2), (2, 5000)])
def test_a_capture_too_thin_to_downscale_is_refused(size: tuple[int, int]) -> None:
    with pytest.raises(ComputerUseError, match="too thin"):
        _ = inline_frame(_capture(*size), DEFAULT_EDGE)


def _center(image: Image.Image, area: tuple[int, int, int, int]) -> tuple[float, float]:
    """The darkness-weighted center of what is drawn in `area`, in `image`'s pixels."""
    part = image.crop(area).convert("F")
    centers: list[float] = []
    for offset, size in ((area[0], (part.width, 1)), (area[1], (1, part.height))):
        means = array("f", part.resize(size, Image.Resampling.BOX).tobytes())
        dark = [255.0 - mean for mean in means]
        centers.append(offset + sum((i + 0.5) * d for i, d in enumerate(dark)) / sum(dark))
    return centers[0], centers[1]


def test_a_mark_read_off_the_jpeg_maps_back_to_where_it_was_drawn(tmp_path: Path) -> None:
    # The short side of this display loses 0.88 px to rounding. Stretching the whole capture
    # over it would move the bottom marks by half a point.
    size = (3456, 2234)
    corners = [(20, 20), (3400, 20), (20, 2180), (3400, 2180)]
    drawn = Image.new("RGB", size, "white")
    for left, top in corners:
        drawn.paste((0, 0, 0), (left, top, left + 32, top + 32))
    path = tmp_path / "capture.png"
    drawn.save(path)

    frame = inline_frame(_capture(*size), DEFAULT_EDGE)
    with Image.open(BytesIO(inline_jpeg(path, frame.width, frame.height))) as jpeg:
        assert (jpeg.format, jpeg.size) == ("JPEG", (frame.width, frame.height))
        gray = jpeg.convert("L")
    half_w, half_h = frame.width // 2, frame.height // 2
    for left, top in corners:
        x0, y0 = half_w * (left > half_w), half_h * (top > half_h)
        found = _center(gray, (x0, y0, x0 + half_w, y0 + half_h))
        assert frame.global_point(*found) == pytest.approx(
            ((left + 16) / 2, (top + 16) / 2), abs=0.1
        )


def test_odd_sizes_and_alpha_encode_at_the_size_of_the_frame(tmp_path: Path) -> None:
    rng = random.Random(7)  # noqa: S311
    path = tmp_path / "capture.png"
    for _ in range(40):
        width, height = rng.randint(257, 700), rng.randint(20, 700)
        Image.new("RGBA", (width, height), (9, 9, 9, 128)).save(path)
        frame = inline_frame(_capture(width, height), MIN_EDGE)
        with Image.open(BytesIO(inline_jpeg(path, frame.width, frame.height))) as jpeg:
            assert jpeg.size == (frame.width, frame.height)


def _noise(path: Path, width: int, height: int) -> Path:
    pixels = random.Random(3).randbytes(width * height * 3)  # noqa: S311
    Image.frombytes("RGB", (width, height), pixels).save(path, compress_level=0)
    return path


def test_only_an_image_over_the_allowed_size_can_exceed_the_byte_limit(tmp_path: Path) -> None:
    worst = _noise(tmp_path / "worst.png", 2576, 1449)
    assert len(inline_jpeg(worst, 2576, 1449)) < 2.5 * 1024 * 1024
    with pytest.raises(ComputerUseError, match="over 3 MiB: use a smaller max_edge"):
        _ = inline_jpeg(_noise(tmp_path / "huge.png", 2600, 2400), 2600, 2400)


def test_a_damaged_capture_is_a_readable_error(tmp_path: Path) -> None:
    path = _noise(tmp_path / "capture.png", 300, 300)
    intact = path.read_bytes()
    second_chunk = intact.index(b"IDAT", intact.index(b"IDAT") + 4)
    _ = path.write_bytes(intact[:second_chunk] + bytes(4) + intact[second_chunk + 4 :])
    with pytest.raises(ComputerUseError, match="not a readable image"):
        _ = inline_jpeg(path, 300, 300)
    _ = path.write_bytes(intact[: len(intact) // 2])
    with pytest.raises(OSError, match="truncated"):
        _ = inline_jpeg(path, 300, 300)
