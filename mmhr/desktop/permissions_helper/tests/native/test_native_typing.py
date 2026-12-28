"""`type`: the key events one text becomes, over an inert event tap."""

from __future__ import annotations

from pathlib import Path

import pytest

from ..support import INPUT_HARNESS, between, helper_source, input_bodies, run_swift

_PRELUDE = r"""
cursorDefault = CGPoint(x: 300, y: 300)
/// What an app receives, one entry per key press: the text of its payload, or its key.
func presses() -> [String] {
    precondition(posted.count % 2 == 0, "a key is still down")
    return stride(from: 0, to: posted.count, by: 2).map { index in
        let down = posted[index], up = posted[index + 1]
        precondition(down.type == .keyDown && up.type == .keyUp && down.code == up.code)
        precondition(down.units == up.units)
        if down.units.isEmpty { return "<\(down.code)>" }
        let text = String(decoding: down.units, as: UTF16.self)
        precondition(Array(text.utf16) == down.units, "a surrogate pair was split")
        return text
    }
}
func type(_ text: String) throws -> Int? { try typeText(["text": text])["typed"] as? Int }
"""

_CASES = {
    "carries only its own flags": r"""
// A new event starts with the modifiers held at that moment. Cmd on a typed "w" closes a window.
userHolds = [.maskCommand, .maskShift]
_ = try type("w\n")
precondition(!posted.isEmpty && posted.allSatisfy { $0.flags.isEmpty }, "typed with \(posted[0].flags)")
""",
    "splits long text at whole characters": r"""
// One event delivers about 20 UTF-16 units and drops the rest without an error.
for text in [
    String(repeating: "0123456789", count: 7) + "end",
    String(repeating: "a", count: 19) + "\u{1F600}\u{20BB7}" + String(repeating: "\u{4E2D}", count: 30),
    String(repeating: "\u{1F600}", count: 21),
] {
    reset(); cursorDefault = CGPoint(x: 300, y: 300)
    let typed = try type(text)
    precondition(typed == text.count, "the reply counts the characters of the whole text")
    precondition(presses().joined() == text)
    precondition(posted.allSatisfy { $0.units.count <= 20 }, "\(posted.map { $0.units.count })")
}
// Text that fits stays one key press.
reset(); cursorDefault = CGPoint(x: 300, y: 300)
_ = try type("exactly twenty units")
precondition(presses() == ["exactly twenty units"])
""",
    "presses Return and Tab": r"""
// AppKit runs a payload that starts with a line break as that key alone and drops the text after it.
let typed = try type("\nname\tvalue\r\nnext\rlast\n\n")
precondition(presses() == ["<36>", "name", "<48>", "value", "<36>", "next", "<36>", "last", "<36>", "<36>"],
             "\(presses())")
precondition(typed == "\nname\tvalue\r\nnext\rlast\n\n".count)
""",
    "types nothing for empty text": r"""
// An empty payload leaves the event its key's own character, an "a".
let typed = try type("")
precondition(typed == 0 && posted.isEmpty, "\(presses())")
""",
    "refuses a text that is too long": r"""
// Every event is allocated before the first is posted: a million tabs would take 600 MB.
let limit = 16_384
for (unit, expected) in [("Q", 820), ("\u{1F600}", 1639), ("\t", limit), ("\n", limit)] {
    reset(); cursorDefault = CGPoint(x: 300, y: 300)
    let longest = String(repeating: unit, count: limit)
    let typed = try type(longest)
    precondition(typed == limit && presses().count == expected, "\(presses().count) key presses")
    for tooLong in [longest + unit, String(repeating: unit, count: 64 * limit)] {
        reset(); cursorDefault = CGPoint(x: 300, y: 300)
        do { _ = try type(tooLong); fatalError("typed \(tooLong.unicodeScalars.count) code points") }
        catch OpError.bad(let message) {
            precondition(message.contains("16384") && !message.contains(unit), message)
        }
        precondition(created == 0 && posted.isEmpty)
    }
}
""",
    "stops between key presses": r"""
cursorScript = [CGPoint(x: 300, y: 300), CGPoint(x: 0, y: 0)]
do { _ = try type("one\ntwo"); fatalError("typed on after the stop gesture") } catch is UserAbort { }
precondition(presses() == ["one"])
""",
    "posts nothing when an event is missing": r"""
_ = try type(String(repeating: "x", count: 45))
let needed = created
precondition(needed == 6)
for failure in 1...needed {
    reset(); cursorDefault = CGPoint(x: 300, y: 300); failAt = failure
    do { _ = try type(String(repeating: "x", count: 45)); fatalError("allocation accepted") }
    catch OpError.bad { }
    precondition(posted.isEmpty)
}
""",
}


@pytest.mark.requires_host("darwin")
@pytest.mark.parametrize("checks", _CASES.values(), ids=_CASES.keys())
def test_typed_text(tmp_path: Path, checks: str) -> None:
    background = helper_source("BackgroundInput.swift")
    program = "\n".join(
        [
            INPUT_HARNESS,
            input_bodies(),
            between(
                background, "/// The down and up events of one key", "/// The window keystrokes"
            ),
            between(background, "/// The flags are set even when", "/// Send `presses`"),
            between(
                helper_source("Input.swift"),
                "/// Longest text of one `type`",
                "// MARK: - Held mouse monitor",
            ),
            _PRELUDE,
            checks,
            'print("passed")',
        ]
    )
    assert run_swift(tmp_path, program) == "passed"
