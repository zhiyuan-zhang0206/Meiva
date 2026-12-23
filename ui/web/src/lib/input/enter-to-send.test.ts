import { describe, expect, it } from "vitest";

import { isSendEnter, type KeyStroke } from "./enter-to-send";

// meiva:note
// A plain Enter on a mouse or trackpad, as a React keydown hands it over; each case
// overrides the one field it is about.
// meiva:link ui/web/src/docs/frontend-components/enter-to-send.md
function stroke(overrides: Partial<KeyStroke> = {}): KeyStroke {
  return {
    key: "Enter",
    shiftKey: false,
    keyCode: 13,
    nativeEvent: { isComposing: false },
    ...overrides,
  };
}

describe("isSendEnter", () => {
  it("a plain Enter sends", () => {
    expect(isSendEnter(stroke(), false)).toBe(true);
  });

  it("Shift+Enter breaks the line instead of sending", () => {
    expect(isSendEnter(stroke({ shiftKey: true }), false)).toBe(false);
  });

  it("Enter that commits an IME candidate does not send (CJK input)", () => {
    expect(isSendEnter(stroke({ nativeEvent: { isComposing: true } }), false)).toBe(false);
  });

  it("the legacy key code 229 marks an IME keydown", () => {
    expect(isSendEnter(stroke({ keyCode: 229 }), false)).toBe(false);
  });

  it("a touch keyboard keeps Enter as a line break (no Shift key to reach it)", () => {
    expect(isSendEnter(stroke(), true)).toBe(false);
  });

});
