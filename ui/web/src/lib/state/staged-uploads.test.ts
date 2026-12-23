import { afterEach, describe, expect, it, vi } from "vitest";

import { UPLOAD_STALL_MS, useStagedUploads } from "./staged-uploads";

const AGENT = "0190a000-0000-7000-8000-00000045a121";

afterEach(() => {
  useStagedUploads.getState().clear();
  vi.useRealTimers();
});

describe("staged uploads", () => {
  it("fails an upload the host stops answering, so the message waiting for it is not held for ever", async () => {
    vi.useFakeTimers();
    const port = { stage: () => new Promise<never>(() => undefined), discard: () => Promise.resolve() };
    const { stage, take, uploaded } = useStagedUploads.getState();
    stage(AGENT, [new File(["x"], "notes.txt")], port, { create: () => "blob:x", revoke: () => undefined });
    const [entry] = take(AGENT, [useStagedUploads.getState().byAgent[AGENT]![0].key]);
    const failed = expect(uploaded(AGENT, [entry.key])).rejects.toThrow("notes.txt");
    await vi.advanceTimersByTimeAsync(UPLOAD_STALL_MS);
    await failed;
  });
});
