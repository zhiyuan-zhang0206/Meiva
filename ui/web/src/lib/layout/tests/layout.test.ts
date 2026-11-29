import { describe, expect, it } from "vitest";

import {
  BAR_CLEAR_TOP_PADDING_CLASS,
  BAR_DIVIDER_CLASS,
  BAR_HEIGHT_CLASS,
  BAR_HEIGHT_PX,
  BAR_STICKY_TOP_CLASS,
  BAR_STICKY_TOP_GAP_PX,
  BAR_STICKY_TOP_MASK_CLASS,
  LAYOUT_INVARIANTS,
  LAYOUT_INVARIANT_IDS,
  LAYOUT_VIEWPORT_TIERS,
} from "../layout";

describe("home title bars", () => {
  it("uses the compact 44px bar with 8px of timeline clearance and sticky turn mask", () => {
    expect(BAR_HEIGHT_PX).toBe(44);
    expect(BAR_HEIGHT_CLASS).toBe("h-11");
    expect(BAR_STICKY_TOP_GAP_PX).toBe(8);
    expect(BAR_CLEAR_TOP_PADDING_CLASS).toBe("pt-[52px]");
    expect(BAR_STICKY_TOP_CLASS).toBe("top-[52px]");
    expect(BAR_STICKY_TOP_MASK_CLASS).toContain("before:-top-2");
    expect(BAR_STICKY_TOP_MASK_CLASS).toContain("before:h-2");
    expect(BAR_STICKY_TOP_MASK_CLASS).toContain("before:bg-background");
    expect(BAR_STICKY_TOP_MASK_CLASS).toContain("before:pointer-events-none");
  });

  it("insets each horizontal divider so adjacent panel segments do not join", () => {
    expect(BAR_DIVIDER_CLASS).toContain("after:inset-x-1");
    expect(BAR_DIVIDER_CLASS).toContain("after:h-px");
  });

  it("leaves each title bar in control of its own positioning context", () => {
    const dividerClasses = BAR_DIVIDER_CLASS.split(" ");
    for (const positionClass of ["static", "fixed", "absolute", "relative", "sticky"]) {
      expect(dividerClasses).not.toContain(positionClass);
    }
  });
});

describe("LAYOUT_INVARIANTS", () => {
  it("ids are the canonical I1–I6 sequence, unique", () => {
    expect(LAYOUT_INVARIANT_IDS).toEqual(["I1", "I2", "I3", "I4", "I5", "I6"]);
    expect(new Set(LAYOUT_INVARIANT_IDS).size).toBe(LAYOUT_INVARIANT_IDS.length);
  });

  it("every invariant names a valid page set", () => {
    const pages = new Set(["timeline", "fleet"]);
    for (const inv of LAYOUT_INVARIANTS) {
      expect(inv.name.length).toBeGreaterThan(0);
      expect(inv.assertion.length).toBeGreaterThan(0);
      expect(inv.pages.length).toBeGreaterThan(0);
      for (const p of inv.pages) expect(pages.has(p)).toBe(true);
    }
  });

  it("the three viewport tiers are exactly 320 / 390 / 768", () => {
    expect([...LAYOUT_VIEWPORT_TIERS]).toEqual([320, 390, 768]);
  });

});
