import { expect, it } from "vitest";
import { overlayHeight } from "./bottom-overlay";

it("keeps steps clear of the dock overhang that pending messages and questions float above the composer", () => {
  expect(overlayHeight({ offsetHeight: 150 }, { offsetHeight: 100 })).toBe(50);
});

it("never reports a negative overhang and rounds partial pixels up", () => {
  expect(overlayHeight({ offsetHeight: 80 }, { offsetHeight: 100 })).toBe(0);
  expect(overlayHeight({ offsetHeight: 100.2 }, { offsetHeight: 100 })).toBe(1);
});
