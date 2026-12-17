import { describe, expect, it } from "vitest";

import { isSyntheticEpochItemId, parseEpochItemId } from "./epoch-id";
import { parseItemId, parseItemIdParts } from "./item-id";

describe("epoch-prefixed item ids", () => {
  it("parses the prefix and leaves the local id to the existing grammar", () => {
    expect(parseEpochItemId("e0.h123.0")).toEqual({ epoch: 0, local: "h123.0" });
    expect(parseEpochItemId("e12.s1.cp.3.0")).toEqual({ epoch: 12, local: "s1.cp.3.0" });
    expect(parseEpochItemId("e2.sw")).toEqual({ epoch: 2, local: "sw" });
    expect(parseItemIdParts("s1.cp.3.0")).toEqual({ rank: 1, checkpointId: "cp", msg: 3, block: 0 });
  });

  it("does not mistake current-epoch or display-only ids for epoch ids", () => {
    for (const id of ["h123.0", "5.0", "s1.cp.3.0", "_marker.1", "live.abc", "e.0", "ex.1.0", "e0"]) {
      expect(parseEpochItemId(id)).toBeNull();
    }
    expect(isSyntheticEpochItemId("e1.sw")).toBe(true);
    expect(isSyntheticEpochItemId("e1.unavailable")).toBe(false);
    expect(isSyntheticEpochItemId("e1.5.0")).toBe(false);
  });

  it("stays opaque to the current-epoch parsers so compact logic never sees it", () => {
    expect(parseItemId("e0.h123.0")).toBeNull();
    expect(parseItemIdParts("e0.h123.0")).toBeNull();
    expect(parseItemIdParts("e0.s1.cp.3.0")).toBeNull();
  });
});

describe("parseItemId", () => {
  it("standard format '5.1' → [5, 1]", () => {
    expect(parseItemId("5.1")).toEqual([5, 1]);
  });

  it("multi-digit msg_idx '123.456' → [123, 456]", () => {
    expect(parseItemId("123.456")).toEqual([123, 456]);
  });

  it("msg_idx=0 '0.0' → [0, 0]", () => {
    expect(parseItemId("0.0")).toEqual([0, 0]);
  });

  it("ephemeral marker '_marker.xxx' → null", () => {
    expect(parseItemId("_marker.exec_start")).toBeNull();
    expect(parseItemId("_marker.compact_done")).toBeNull();
  });

  it("non-standard format → null", () => {
    expect(parseItemId("not-an-id")).toBeNull();
    expect(parseItemId("")).toBeNull();
    expect(parseItemId("a.b")).toBeNull();
  });

  it("more than three parts '1.2.3' → null", () => {
    expect(parseItemId("1.2.3")).toBeNull();
  });
});
