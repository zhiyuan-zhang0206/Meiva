from __future__ import annotations

import pytest

from ..errors import ComputerUseError
from ..targets import (
    AppTarget,
    CaptureFrame,
    CaptureRegion,
    CoordinateSpace,
    WindowPoint,
    WindowTarget,
    app_selector,
)


@pytest.mark.parametrize(
    "value",
    [
        None,
        {"x": 0, "y": 0, "w": 0, "h": 20},
        {"x": False, "y": 0, "w": 20, "h": 20},
    ],
)
def test_region_rejects_invalid_raw_inputs(value: object) -> None:
    with pytest.raises(ComputerUseError):
        CaptureRegion.parse(value)


@pytest.mark.parametrize(
    "value",
    [
        {},
        {"pid": 123},
        {"pid": 123, "window_id": True},
        {"pid": "123", "window_id": 9},
        {"pid": 0, "window_id": 9},
        {"pid": 2**31, "window_id": 9},
        {"pid": 123, "window_id": 2**32},
        {"pid": 123, "window_id": 9, "app": "Mail"},
    ],
)
def test_window_identity_rejects_partial_or_invalid_selectors(value: object) -> None:
    with pytest.raises(ComputerUseError):
        WindowTarget.parse(value)


@pytest.mark.parametrize("value", ["", "  ", False, 123])
def test_explicit_app_selector_never_defaults_invalid_input(value: object) -> None:
    with pytest.raises(ComputerUseError):
        app_selector(value)


def test_region_frame_can_be_passed_back_without_manual_coordinate_conversion() -> None:
    frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, -300, 20, 2, 400, 200)
    returned = frame.as_dict()
    assert CaptureFrame.parse(returned).global_point(100, 50) == (-250, 45)


@pytest.mark.parametrize("point", [(-1, 50), (400, 50), (50, 200), (True, 50), (float("nan"), 50)])
def test_region_frame_refuses_outside_or_invalid_pointer_coordinates(
    point: tuple[object, object],
) -> None:
    frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, 10, 20, 2, 400, 200)
    with pytest.raises(ComputerUseError):
        frame.global_point(*point)


def test_window_frame_never_falls_back_to_global_hid_input() -> None:
    frame = CaptureFrame(CoordinateSpace.WINDOW_PIXELS, 10, 20, 2, 400, 200, WindowTarget(123, 9))
    assert CaptureFrame.parse(frame.as_dict()) == frame
    with pytest.raises(ComputerUseError, match=r"only a single left click.*focus_app"):
        frame.global_point(100, 50)


@pytest.mark.parametrize(
    ("scale", "pixels", "pixel", "point", "tolerance"),
    [
        (2, (1600, 1200), (100, 51), (50, 25.5), 1.5),
        (1, (800, 600), (799, 0), (799, 0), 2),
        # An inline image of the same window: 1568 of its 1600 pixels.
        (1.96, (1568, 1176), (98, 49), (50, 25), 1 + 1 / 1.96),
        (0.5, (400, 300), (0, 299), (0, 598), 3),
    ],
)
def test_a_window_frame_maps_to_points_of_its_window_wherever_that_is(
    scale: float,
    pixels: tuple[int, int],
    pixel: tuple[float, float],
    point: tuple[float, float],
    tolerance: float,
) -> None:
    window = WindowTarget(123, 9)
    for x, y in [(0, 0), (-300, 7000)]:
        frame = CaptureFrame(CoordinateSpace.WINDOW_PIXELS, x, y, scale, *pixels, window)
        mapped = CaptureFrame.parse(frame.as_dict()).window_point(*pixel)
        assert mapped == WindowPoint(window, *point, 800, 600, tolerance)


@pytest.mark.parametrize(
    "point",
    [(-1, 50), (400, 50), (50, 200), (50, -0.1), (True, 50), ("1", 50), (50, None)]
    + [(bad, 50) for bad in (float("nan"), float("inf"), 10**400)],
)
def test_a_window_frame_refuses_points_outside_it_or_that_are_no_numbers(
    point: tuple[object, object],
) -> None:
    frame = CaptureFrame(CoordinateSpace.WINDOW_PIXELS, 10, 20, 2, 400, 200, WindowTarget(123, 9))
    with pytest.raises(ComputerUseError):
        _ = frame.window_point(*point)


def test_a_window_frame_whose_size_overflows_is_refused() -> None:
    frame = CaptureFrame(CoordinateSpace.WINDOW_PIXELS, 0, 0, 5e-324, 4, 2, WindowTarget(123, 9))
    with pytest.raises(ComputerUseError, match="mapped width"):
        _ = frame.window_point(0, 0)


def test_a_region_frame_has_no_window_to_map_to() -> None:
    frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, 10, 20, 2, 400, 200)
    with pytest.raises(ComputerUseError, match="only a window_pixels frame"):
        _ = frame.window_point(1, 1)


@pytest.mark.parametrize(
    "changes",
    [
        {"coordinate_space": "screen"},
        {"scale": 0},
        {"scale": float("inf")},
        {"scale": True},
        {"pixels": {"width": 0, "height": 200}},
        {"origin": {"x": 0}},
        {"target": {"pid": 123, "window_id": 9}},
    ],
)
def test_malformed_frame_never_changes_the_coordinate_contract(changes: dict[str, object]) -> None:
    frame = CaptureFrame(CoordinateSpace.REGION_PIXELS, 0, 0, 2, 400, 200).as_dict()
    with pytest.raises(ComputerUseError):
        CaptureFrame.parse({**frame, **changes})


@pytest.mark.parametrize(
    "value",
    [
        None,
        {},
        {"app": "Mail"},
        {"pid": 123, "bundle_id": "com.apple.mail"},
        {"pid": False},
        {"pid": "123"},
        {"pid": 2**31},
        {"bundle_id": " "},
    ],
)
def test_foreground_app_target_requires_one_exact_native_selector(value: object) -> None:
    with pytest.raises(ComputerUseError):
        AppTarget.parse(value)
