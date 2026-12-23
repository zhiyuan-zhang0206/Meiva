import { afterEach, describe, expect, it, vi } from "vitest";

import { spacedReads } from "./watched-files";

describe("spacedReads", () => {
  afterEach(() => vi.useRealTimers());

  it("lets a slow read finish while the file keeps changing, then reads it once more", async () => {
    vi.useFakeTimers();
    const finish: (() => void)[] = [];
    const changed = spacedReads(() => new Promise<void>((resolve) => finish.push(resolve)));
    const file = { scope: "agent:host", target: { path: "log.txt" }, queryKey: ["log.txt"] };

    for (let change = 0; change < 4; change++) {
      changed(file);
      await vi.advanceTimersByTimeAsync(400);
    }
    expect(finish).toHaveLength(1);

    finish[0]();
    await vi.advanceTimersByTimeAsync(1_000);
    expect(finish).toHaveLength(2);

    finish[1]();
    await vi.advanceTimersByTimeAsync(5_000);
    expect(finish).toHaveLength(2);
  });
});
