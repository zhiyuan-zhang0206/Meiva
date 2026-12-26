"""OCR, text matching, and the find_text/click_text tools for computer-mcp."""

from __future__ import annotations

from pathlib import Path
from typing import TypedDict
from uuid import UUID

import meiva_meta_harness.desktop.computer.ocr as ocr_mod
from base.host.boundary.fields import int_field
from meiva_meta_harness.desktop.computer.errors import ComputerUseError
from meiva_meta_harness.desktop.computer.ocr import OcrCache, OcrItem
from meiva_meta_harness.desktop.computer.screen import DesktopHelper, capture_screen, to_logical


def _ocr_screen(
    path: Path, ocr_cache: OcrCache | None, *, home: Path, swiftc: str | None
) -> list[OcrItem]:
    """Recognize text in a fresh capture and record it in the OCR cache.

    Strict where the snapshot tool is soft: find_text/click_text exist to act
    on recognized text, so an OCR failure here is an error, never a silent
    empty list. The cache entry (also written by snapshot include_ocr) serves
    find_text(snapshot_fresh=false), so a caller can search the exact screen
    it just saw without paying for a second capture.
    """
    try:
        items = ocr_mod.ocr_image(path, home=home, swiftc=swiftc)
    except ocr_mod.OcrError as e:
        raise ComputerUseError(f"ocr failed: {e}") from e
    if ocr_cache is not None:
        ocr_cache["items"] = items
    return items


def validate_text_query(query: str, mode: str) -> None:
    """Shared argument validation for the OCR text tools.

    A blank query or an unknown match mode is a caller bug — fail fast with a
    readable error (same stance as the daemon's required-argument check).
    """
    if not query.strip():
        raise ComputerUseError("text must be a non-empty string")
    if mode not in ("contains", "exact"):
        raise ComputerUseError(f"match must be 'contains' or 'exact', got {mode!r}")


# meiva:note
# One matching OCR box: its physical-pixel box, its center (the click target) and its 0-based
# position in the returned reading order.
class OcrMatch(TypedDict):
    text: str
    x: float
    y: float
    w: float
    h: float
    cx: float
    cy: float
    index: int


# meiva:note
# An `OcrMatch` before its reading-order position is known.
class _Box(TypedDict):
    text: str
    x: float
    y: float
    w: float
    h: float
    cx: float
    cy: float


def match_ocr_boxes(items: list[OcrItem], query: str, mode: str) -> list[OcrMatch]:
    """OCR boxes matching ``query``, in reading order (top-to-bottom, then
    left-to-right).

    Both modes are case-insensitive — Vision echoes title case a caller may
    have typed lower, and CJK has no case to lose. Each match keeps its
    physical-pixel box and gains the center (cx/cy, the click target) and its
    0-based position in the returned ordering (the index click_text acts on).
    """
    needle = query.casefold()
    boxes: list[_Box] = []
    for item in items:
        text = item["text"]
        folded = text.casefold()
        hit = folded == needle if mode == "exact" else needle in folded
        if not hit:
            continue
        x, y, w, h = item["x"], item["y"], item["w"], item["h"]
        boxes.append(
            {
                "text": text,
                "x": x,
                "y": y,
                "w": w,
                "h": h,
                "cx": x + w / 2,
                "cy": y + h / 2,
            }
        )
    boxes.sort(key=lambda m: (m["y"], m["x"]))
    return [{**box, "index": position} for position, box in enumerate(boxes)]


def find_text_tool(
    helper: DesktopHelper,
    args: dict[str, object],
    agent_id: UUID | None,
    ocr_cache: OcrCache | None,
    *,
    stamp: str,
    home: Path,
    swiftc: str | None,
) -> dict[str, object]:
    """find_text: OCR the screen and return the boxes matching ``text``.

    Fresh capture by default. snapshot_fresh=false searches the last OCR
    result instead (the screen a snapshot include_ocr / find_text / click_text
    most recently read) — the result reports fresh:false so the caller knows
    it answers an older screen. OCR failure is an error, never an empty list:
    this tool exists to act on text.
    """
    query = str(args.get("text") or "")
    mode = str(args.get("match") or "contains")
    validate_text_query(query, mode)
    cached_items = ocr_cache.get("items") if ocr_cache is not None else None
    if not args.get("snapshot_fresh", True) and cached_items is not None:
        items = cached_items  # the screen the caller last saw
        fresh = False
    else:
        path, _size, scale, _pixels = capture_screen(helper, agent_id, stamp=stamp, home=home)
        items = _ocr_screen(path, ocr_cache, home=home, swiftc=swiftc)
        if ocr_cache is not None:
            ocr_cache["scale"] = scale
        fresh = True
    matches = match_ocr_boxes(items, query, mode)
    return {
        "query": query,
        "match": mode,
        "fresh": fresh,
        "count": len(matches),
        "matches": matches,
    }


def click_text_tool(
    helper: DesktopHelper,
    args: dict[str, object],
    agent_id: UUID | None,
    ocr_cache: OcrCache | None,
    *,
    stamp: str,
    home: Path,
    swiftc: str | None,
) -> dict[str, object]:
    """click_text: OCR -> locate -> click, one audited action.

    Always reads the screen fresh: the click must land on what is there NOW,
    not on a cached capture the screen may have moved past. The capture also
    measures the scale this click converts with. index picks among multiple
    matches in the same reading order find_text returns; a missing match or
    an out-of-range index is a readable error — the tool never clicks blind.
    """
    query = str(args.get("text") or "")
    mode = str(args.get("match") or "contains")
    index = int_field(args, "index") if "index" in args else 0
    validate_text_query(query, mode)
    if index < 0:
        raise ComputerUseError("index must be >= 0")
    path, _size, scale, _pixels = capture_screen(helper, agent_id, stamp=stamp, home=home)
    matches = match_ocr_boxes(_ocr_screen(path, ocr_cache, home=home, swiftc=swiftc), query, mode)
    if not matches:
        raise ComputerUseError(f"no on-screen text matching {query!r} (match={mode})")
    if index >= len(matches):
        raise ComputerUseError(
            f"{query!r} matched {len(matches)} box(es); index {index} is out of range"
        )
    box = matches[index]
    clicked = helper.click(
        to_logical(box["cx"], scale),
        to_logical(box["cy"], scale),
        double=False,
    )
    return {
        "clicked": clicked["clicked"],
        "double": clicked["double"],
        "text": box["text"],
        "x": box["cx"],
        "y": box["cy"],
        "scale": scale,
    }
