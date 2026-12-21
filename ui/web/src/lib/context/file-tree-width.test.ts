import { describe, expect, it } from "vitest";

import type { BrowserStorage } from "@/lib/browser/browser";
import {
  clampFileTreeWidth,
  FILE_TREE_DEFAULT_WIDTH,
  FILE_TREE_MAX_WIDTH,
  FILE_TREE_MIN_WIDTH,
  readFileTreeWidth,
  writeFileTreeWidth,
} from "./file-tree-width";

function memoryStorage(initial?: Record<string, string>): BrowserStorage {
  const map = new Map(Object.entries(initial ?? {}));
  return {
    read(key) {
      return map.has(key) ? { state: "found", value: map.get(key)! } : { state: "absent" };
    },
    write(key, value) {
      map.set(key, value);
      return "stored";
    },
    remove(key) {
      map.delete(key);
      return "removed";
    },
  };
}

describe("file-tree-width", () => {
  it("clamps widths to min, max, and 55% container cap", () => {
    expect(clampFileTreeWidth(80)).toBe(FILE_TREE_MIN_WIDTH);
    expect(clampFileTreeWidth(900)).toBe(FILE_TREE_MAX_WIDTH);
    expect(clampFileTreeWidth(400, 600)).toBe(330);
    expect(clampFileTreeWidth(200, 200)).toBe(FILE_TREE_MIN_WIDTH);
    expect(clampFileTreeWidth(Number.NaN)).toBe(FILE_TREE_DEFAULT_WIDTH);
    expect(clampFileTreeWidth(275.6)).toBe(276);
  });

  it("persists valid widths and defaults on absent or corrupt values", () => {
    const storage = memoryStorage();
    expect(readFileTreeWidth(storage)).toBe(FILE_TREE_DEFAULT_WIDTH);

    writeFileTreeWidth(storage, 312);
    expect(readFileTreeWidth(storage)).toBe(312);

    writeFileTreeWidth(storage, 999);
    expect(readFileTreeWidth(storage)).toBe(FILE_TREE_MAX_WIDTH);

    const corrupt = memoryStorage({ "meiva.home.fileTreeWidth": "not-a-number" });
    expect(readFileTreeWidth(corrupt)).toBe(FILE_TREE_DEFAULT_WIDTH);
  });
});
