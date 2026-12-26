from __future__ import annotations

from pathlib import Path

import pytest

from base.host.proc import run_bounded

from .test_native_ax_actions import ax_program


@pytest.mark.requires_host("darwin")
def test_ax_trees_are_local_to_the_observed_process(tmp_path: Path) -> None:
    checks = r"""
reset()
let editor = NSWorkspace.shared.runningApplications[0]
let viewer = NSRunningApplication(localizedName: "Viewer", bundleIdentifier: nil, processIdentifier: 8001)
NSWorkspace.shared.runningApplications.append(viewer)
func walk(_ app: NSRunningApplication, scope: Int? = nil) throws -> Int {
    pidValue = app.processIdentifier
    var req: [String: Any] = ["pid": Int(pidValue)]
    if let scope = scope { req["scope"] = scope; req["scope_fp"] = "known" }
    let nodes = try axTree(req)["nodes"] as! [[String: Any]]
    precondition(nodes.count == 1)
    return nodes[0]["id"] as! Int
}
let a = try walk(editor)
let b = try walk(viewer)
let scoped = try walk(editor, scope: a)
precondition(a < b && b < scoped)
offered = ["AXPress"]
elementWindow = windowRef
let action = try axAct(request("press", ["id": a]))
precondition(action["completed"] as? Bool == true && mutations == ["action:AXPress"])
let fresh = try walk(editor)
for expired in [a, scoped, b] {
    let result = try axAct(request("press", ["id": expired]))
    precondition(result["stale"] as? Bool == true && mutations.count == 1)
}
_ = try walk(viewer, scope: b)
_ = try walk(editor, scope: fresh)
viewer.isTerminated = true
_ = try walk(editor)
precondition(axElementTables[8001] == nil)
precondition(axElementTables[9001]?.count == 1)
// An empty walk still replaces this PID's table.
windows = []
let empty = try axTree(["pid": 9001])
precondition(empty["visited"] as? Int == 0 && axElementTables[9001]?.isEmpty != false)
// Bound both repeated scoped reads of one app and many live app walks.
windows = [windowRef]
let current = try walk(editor)
private let entry = axElementTables[9001]![current]!
for i in 1...axEntryLimit { axElementTables[9001]![current + i] = entry }
axNextElementID = current + axEntryLimit + 1
_ = try walk(editor, scope: current)
precondition(axElementTables[9001]?.count == axEntryLimit && axElementTables[9001]?[current] == nil)
for i in 1...axTableLimit {
    let app = NSRunningApplication(localizedName: nil, bundleIdentifier: nil, processIdentifier: pid_t(i))
    axElementTables[app.processIdentifier] = [:]
    recordAXWalk(app)
}
precondition(axElementTables.count == axTableLimit && axElementTables[9001] == nil)
print("per-PID AX passed")
"""
    program = tmp_path / "tables.swift"
    _ = program.write_text(ax_program() + checks)
    result = run_bounded(["swift", str(program)], timeout=60, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "per-PID AX passed"
