import { describe, expect, it } from "vitest";

import {
  BAR_CLEAR_TOP_PADDING_CLASS,
  BAR_DIVIDER_CLASS,
  BAR_HEIGHT_CLASS,
  BAR_HEIGHT_PX,
  BAR_STICKY_TOP_CLASS,
  BAR_STICKY_TOP_GAP_PX,
  BAR_STICKY_TOP_MASK_CLASS,
} from "../layout";

describe("home title bars", () => {
  it("uses the compact 36px bar with 8px of timeline clearance and sticky turn mask", () => {
    expect(BAR_HEIGHT_PX).toBe(36);
    expect(BAR_HEIGHT_CLASS).toBe("h-9");
    expect(BAR_STICKY_TOP_GAP_PX).toBe(8);
    expect(BAR_CLEAR_TOP_PADDING_CLASS).toBe("pt-[44px]");
    expect(BAR_STICKY_TOP_CLASS).toBe("top-[44px]");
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
