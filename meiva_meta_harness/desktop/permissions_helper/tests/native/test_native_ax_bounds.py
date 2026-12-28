"""The bounds of accessibility reads: numbers a request may carry, and how long an app may take."""

from __future__ import annotations

from pathlib import Path

import pytest

from ..support import between, helper_source, run_swift
from .test_native_ax_actions import ax_program

_CASES = {
    "walk limits of any size": r"""
// The first two parse from ordinary JSON; the last is what -1e999 parses to.
for huge in [1e30, -1e30, -Double.infinity] {
    for field in ["max_nodes", "max_depth"] {
        reset()
        let walk = try axTree(["pid": 9001, field: huge])
        precondition(walk["visited"] as? Int == 1)
    }
}
""",
    "an element id that is no id": r"""
for id in [1e30, -Double.infinity, 7.5] {
    reset()
    refused("press", ["id": id], containing: "numeric id")
}
reset(); offered = ["AXPress"]
let pressed = try axAct(request("press", ["id": 7]))
precondition(pressed["completed"] as? Bool == true)
""",
    "every element of a walk": r"""
reset()
freshValues[11] = [AXUIElementCreateApplication(9005)] as CFArray
let walk = try axTree(["pid": 9001, "max_depth": 3])
precondition(walk["visited"] as? Int == 3)
precondition(unbounded.isEmpty, "read without a timeout: \(unbounded)")
""",
    "the focused window": r"""
var origin = CGPoint(x: 5, y: 6), size = CGSize(width: 70, height: 80)
reset()
focusedWindow = windowRef
freshValues[6] = AXValueCreate(.cgPoint, &origin)!
freshValues[7] = AXValueCreate(.cgSize, &size)!
let frame = try axWindowInfo(["app": "Editor"])
precondition(frame["x"] as? CGFloat == 5 && frame["y"] as? CGFloat == 6)
precondition(frame["w"] as? CGFloat == 70 && frame["h"] as? CGFloat == 80)
precondition(unbounded.isEmpty, "read without a timeout: \(unbounded)")
""",
    "a window that gives no geometry": r"""
func problem() -> String {
    do { return "accepted \(try axWindowInfo(["app": "Editor"]))" }
    catch OpError.bad(let message) { return message } catch { fatalError("\(error)") }
}
reset()
focusedWindow = windowRef
var why = problem()
precondition(why.contains("geometry"), why)
// Not an element at all.
focusedWindow = "window" as CFString
why = problem()
precondition(why.contains("no focused window"), why)
""",
}


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize("checks", _CASES.values(), ids=_CASES.keys())
def test_ax_reads_are_bounded_for(tmp_path: Path, checks: str) -> None:
    window_info = between(
        helper_source("Accessibility.swift"), "func axWindowInfo(", "// MARK: - AX tree"
    )
    program = ax_program(window_info) + checks + 'print("passed")\n'
    assert run_swift(tmp_path, program) == "passed"
