// meiva:note
// @vitest-environment happy-dom

import { renderHook } from "@testing-library/react";
import { describe, expect, it } from "vitest";

import { useTimeFormat } from "./use-time-format";

const INSTANT = "2026-10-17T08:26:07.250Z";
process.env.TZ = "UTC";

describe("useTimeFormat", () => {
  it("uses a 24-hour clock with no zone name", () => {
    const { result } = renderHook(() => useTimeFormat());
    expect(result.current.clockFormat).toBe("24h");
    expect(result.current.formatAbsolute(INSTANT)).toBe("2026-10-17 Sat 08:26:07");
    expect(result.current.formatShort(INSTANT)).toBe("10/17 08:26");
    expect(
      result.current.formatUpcoming(
        "2026-10-18T15:21:00Z",
        new Date("2026-10-17T16:26:00Z"),
      ),
    ).toBe("Tomorrow 15:21");
  });
});
