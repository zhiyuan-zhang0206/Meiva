"""Explicit observation selectors and logical screen regions.

Selectors are carried by each call. This module keeps no selected-app state;
native callers resolve identities against the live window server each time.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from typing import NotRequired, TypedDict, TypeGuard

from .errors import ComputerUseError


def _is_object_dict(value: object) -> TypeGuard[dict[object, object]]:
    return isinstance(value, dict)


def _integer(value: object, name: str, *, positive: bool = False) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ComputerUseError(f"{name} must be an integer")
    if positive and value <= 0:
        raise ComputerUseError(f"{name} must be positive")
    return value


def _object(value: object, name: str, keys: set[str]) -> dict[str, object]:
    if not _is_object_dict(value):
        raise ComputerUseError(f"{name} must contain exactly {', '.join(sorted(keys))}")
    entries: dict[str, object] = {k: v for k, v in value.items() if isinstance(k, str)}
    if len(entries) != len(value) or set(entries) != keys:
        raise ComputerUseError(f"{name} must contain exactly {', '.join(sorted(keys))}")
    return entries


@dataclass(frozen=True)
class CaptureRegion:
    """A rectangle in global logical points, with an upper-left origin."""

    x: int
    y: int
    w: int
    h: int

    @classmethod
    def parse(cls, value: object) -> CaptureRegion:
        parsed = _object(value, "region", {"x", "y", "w", "h"})
        return cls(
            _integer(parsed["x"], "region.x"),
            _integer(parsed["y"], "region.y"),
            _integer(parsed["w"], "region.w", positive=True),
            _integer(parsed["h"], "region.h", positive=True),
        )


@dataclass(frozen=True)
class WindowTarget:
    """A window-server ID paired with its owning process identity."""

    pid: int
    window_id: int

    @staticmethod
    def schema() -> dict[str, object]:
        """The one shape of a window selector, for observation and for background input."""
        return {
            "type": "object",
            "properties": {
                "pid": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                "window_id": {"type": "integer", "minimum": 1, "maximum": 2**32 - 1},
            },
            "required": ["pid", "window_id"],
            "additionalProperties": False,
        }

    @classmethod
    def parse(cls, value: object) -> WindowTarget:
        parsed = _object(value, "target", {"pid", "window_id"})
        pid = _integer(parsed["pid"], "target.pid", positive=True)
        window_id = _integer(parsed["window_id"], "target.window_id", positive=True)
        if pid > 2**31 - 1 or window_id > 2**32 - 1:
            raise ComputerUseError("target identifiers exceed the native range")
        return cls(pid, window_id)


@dataclass(frozen=True)
class AppTarget:
    """One running app selected by PID or an unambiguous bundle identifier."""

    pid: int | None = None
    bundle_id: str | None = None

    @staticmethod
    def schema() -> dict[str, object]:
        """The same explicit process selector for observation and activation."""
        return {
            "oneOf": [
                {
                    "type": "object",
                    "properties": {"pid": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1}},
                    "required": ["pid"],
                    "additionalProperties": False,
                },
                {
                    "type": "object",
                    "properties": {"bundle_id": {"type": "string", "minLength": 1}},
                    "required": ["bundle_id"],
                    "additionalProperties": False,
                },
            ]
        }

    @classmethod
    def parse(cls, value: object) -> AppTarget:
        if not _is_object_dict(value):
            raise ComputerUseError("app target must be an object")
        entries: dict[str, object] = {k: v for k, v in value.items() if isinstance(k, str)}
        if len(entries) != len(value):
            raise ComputerUseError("app target must contain exactly pid or bundle_id")
        if set(entries) == {"pid"}:
            pid = _integer(entries["pid"], "app target.pid", positive=True)
            if pid > 2**31 - 1:
                raise ComputerUseError("app target.pid exceeds the native range")
            return cls(pid=pid)
        if set(entries) == {"bundle_id"}:
            bundle_id = entries["bundle_id"]
            if not isinstance(bundle_id, str) or not bundle_id.strip():
                raise ComputerUseError("app target.bundle_id must be a nonempty string")
            return cls(bundle_id=bundle_id)
        raise ComputerUseError("app target must contain exactly pid or bundle_id")


def app_selector(value: object) -> str | None:
    """Validate an optional exact display-name or bundle-ID selector."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ComputerUseError("app must be a nonempty display name or bundle identifier")
    return value


class CoordinateSpace(StrEnum):
    REGION_PIXELS = "region_pixels"
    WINDOW_PIXELS = "window_pixels"


class FrameOrigin(TypedDict):
    x: float
    y: float


class FramePixels(TypedDict):
    width: int
    height: int


class TargetIdentity(TypedDict):
    pid: int
    window_id: int


class ObservationFrame(TypedDict):
    """A stateless screenshot-local pixel frame returned to the caller."""

    coordinate_space: str
    origin: FrameOrigin
    scale: float
    pixels: FramePixels
    target: NotRequired[TargetIdentity]


def _number(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ComputerUseError(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise ComputerUseError(f"{name} must be a finite number") from None
    if not isfinite(number):
        raise ComputerUseError(f"{name} must be a finite number")
    return number


@dataclass(frozen=True)
class WindowPoint:
    """A point of one window, in logical points from its top-left corner, and the size the window
    had when it was captured, which is known to within `size_tolerance` points."""

    target: WindowTarget
    x: float
    y: float
    width: float
    height: float
    size_tolerance: float


@dataclass(frozen=True)
class CaptureFrame:
    """Explicit pixel origin and scale. A window frame maps to its window, never to the screen."""

    coordinate_space: CoordinateSpace
    x: float
    y: float
    scale: float
    width: int
    height: int
    target: WindowTarget | None = None

    @classmethod
    def parse(cls, value: object) -> CaptureFrame:
        required = {"coordinate_space", "origin", "scale", "pixels"}
        if not _is_object_dict(value):
            raise ComputerUseError("frame must be an object")
        entries: dict[str, object] = {k: v for k, v in value.items() if isinstance(k, str)}
        if len(entries) != len(value) or not required <= set(entries) <= required | {"target"}:
            raise ComputerUseError("frame needs coordinate_space, origin, scale and pixels")
        raw_space = entries["coordinate_space"]
        if not isinstance(raw_space, str):
            raise ComputerUseError("unknown frame coordinate_space")
        try:
            space = CoordinateSpace(raw_space)
        except ValueError:
            raise ComputerUseError("unknown frame coordinate_space") from None
        origin = _object(entries["origin"], "frame.origin", {"x", "y"})
        pixels = _object(entries["pixels"], "frame.pixels", {"width", "height"})
        scale = _number(entries["scale"], "frame.scale")
        if scale <= 0:
            raise ComputerUseError("frame.scale must be positive")
        target = WindowTarget.parse(entries["target"]) if "target" in entries else None
        if (space == CoordinateSpace.WINDOW_PIXELS) != (target is not None):
            raise ComputerUseError("only window_pixels frames require a target")
        return cls(
            space,
            _number(origin["x"], "frame.origin.x"),
            _number(origin["y"], "frame.origin.y"),
            scale,
            _integer(pixels["width"], "frame.pixels.width", positive=True),
            _integer(pixels["height"], "frame.pixels.height", positive=True),
            target,
        )

    def as_dict(self) -> ObservationFrame:
        frame: ObservationFrame = {
            "coordinate_space": self.coordinate_space.value,
            "origin": {"x": self.x, "y": self.y},
            "scale": self.scale,
            "pixels": {"width": self.width, "height": self.height},
        }
        if self.target is not None:
            frame["target"] = {"pid": self.target.pid, "window_id": self.target.window_id}
        return frame

    def _pixel(self, x: object, y: object) -> tuple[float, float]:
        px, py = _number(x, "x"), _number(y, "y")
        if not (0 <= px < self.width and 0 <= py < self.height):
            raise ComputerUseError("point is outside the observation frame")
        return px, py

    def window_point(self, x: object, y: object) -> WindowPoint:
        """Map a pixel of a window capture to that window, wherever the window is now."""
        if self.target is None:
            raise ComputerUseError("only a window_pixels frame has points of a window")
        px, py = self._pixel(x, y)
        return WindowPoint(
            self.target,
            px / self.scale,
            py / self.scale,
            _number(self.width / self.scale, "mapped width"),
            _number(self.height / self.scale, "mapped height"),
            # One point for the window server's own rounding, and one pixel because a downscaled
            # frame rounds its short side down.
            1.0 + 1.0 / self.scale,
        )

    def global_point(self, x: object, y: object) -> tuple[float, float]:
        """Map a region-local pixel to shared-desktop logical points.

        A window capture shows the window alone, which may be covered or off the screen, so its
        pixels are no place to send the pointer.
        """
        if self.coordinate_space == CoordinateSpace.WINDOW_PIXELS:
            raise ComputerUseError(
                "a window frame supports only a single left click, which stays in the background; "
                "for other pointer input call focus_app, then capture the screen or a region"
            )
        px, py = self._pixel(x, y)
        return (
            _number(self.x + px / self.scale, "mapped x"),
            _number(self.y + py / self.scale, "mapped y"),
        )
