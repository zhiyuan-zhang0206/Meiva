import { expect, it, vi } from "vitest";

import { createLazyChunk } from "../lazy-chunk";

it("reports once for a failed attempt, drops it, and retries on the next call", async () => {
  const report = vi.fn();
  let attempts = 0;
  const chunk = createLazyChunk({
    name: "test",
    report,
    importModule: () => {
      attempts += 1;
      return attempts === 1 ? Promise.reject(new Error("chunk load failed")) : Promise.resolve("renderer");
    },
  });

  await expect(chunk.load()).rejects.toThrow("chunk load failed");
  expect(report).toHaveBeenCalledTimes(1);
  expect(report).toHaveBeenCalledWith("[test] failed to load chunk: chunk load failed");
  expect(chunk.peek()).toBeNull();

  await expect(chunk.load()).resolves.toBe("renderer");
  expect(attempts).toBe(2);
  expect(chunk.peek()).toBe("renderer");
  expect(report).toHaveBeenCalledTimes(1);
});
