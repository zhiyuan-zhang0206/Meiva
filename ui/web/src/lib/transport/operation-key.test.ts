import { describe, expect, it } from "vitest";

import { operationKeyFrom } from "./operation-key";
import type { KeySource } from "./transport";

function keysWithoutRandomUUID(): KeySource {
  let next = 0;
  return {
    randomUUID: null,
    getRandomValues: (bytes) => {
      next += 1;
      bytes.fill(next);
      return bytes;
    },
  };
}

const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/;

describe("operationKeyFrom", () => {
  it("falls back to a version-4 UUID from random bytes on a plain-HTTP origin", () => {
    const keys = keysWithoutRandomUUID();
    const first = operationKeyFrom(keys);
    expect(first).toMatch(UUID_V4);
    expect(first).toBe("01010101-0101-4101-8101-010101010101");
    expect(operationKeyFrom(keys)).toBe("02020202-0202-4202-8202-020202020202");
  });
});
