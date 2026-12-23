// meiva:note
// @vitest-environment happy-dom

import { describe, expect, it } from "vitest";

import { newOperationKey, operationKeyFrom } from "./operation-key";
import { systemKeySource } from "./system-transport";

const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

describe("system transport over the platform's own globals", () => {
  it("mints distinct operation keys from the platform's randomness", () => {
    const first = newOperationKey();
    expect(first).toMatch(UUID);
    expect(newOperationKey()).not.toBe(first);
    expect(operationKeyFrom(systemKeySource())).toMatch(UUID);
  });

});
