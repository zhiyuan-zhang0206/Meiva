import { afterEach, describe, expect, it, vi } from "vitest";

import type { HostAttachmentUpload } from "../transport/host/live";
import { UPLOAD_STALL_MS, useStagedUploads } from "./staged-uploads";

const AGENT = "0190a000-0000-7000-8000-00000045a121";
const FILE = new File(["note"], "notes.txt");
const receipt = (id: string) => ({ file_id: id, name: FILE.name, size: FILE.size, content_type: "text/plain" });
const uploads = () => useStagedUploads.getState();
const entries = () => uploads().byAgent[AGENT] ?? [];
const objectUrls = { create: vi.fn(() => "blob:x"), revoke: vi.fn() };

function uploadPort() {
  const stage = vi.fn<HostAttachmentUpload["stage"]>().mockImplementation(
    (_file, _progress, _signal, id) => id ? Promise.resolve(receipt(id)) : Promise.reject(new Error("No upload ID")),
  );
  return { stage, discard: vi.fn<(id: string) => Promise<void>>().mockResolvedValue(undefined) };
}

afterEach(() => {
  useStagedUploads.getState().clear();
  vi.useRealTimers();
});

describe("staged uploads", () => {
  it("discards only the selected entry when the same file is staged twice", async () => {
    const port = uploadPort();
    uploads().stage(AGENT, [FILE, FILE], port, objectUrls);
    await vi.waitFor(() => expect(entries().map((entry) => entry.status)).toEqual(["ready", "ready"]));
    const [first, second] = entries();
    expect(first.fileId).toBe(first.uploadId);
    expect(second.fileId).toBe(second.uploadId);
    expect(first.uploadId).not.toBe(second.uploadId);
    uploads().remove(AGENT, first.key, port);
    expect(port.discard.mock.calls).toEqual([[first.fileId]]);
    expect(entries()).toEqual([second]);
  });

  it("cleans up a removed upload's late receipt without discarding the replacement", async () => {
    const port = uploadPort();
    const late = Promise.withResolvers<ReturnType<typeof receipt>>();
    port.stage.mockReturnValueOnce(late.promise);
    uploads().stage(AGENT, [FILE], port, objectUrls);
    const [first] = entries();
    uploads().remove(AGENT, first.key, port);
    uploads().stage(AGENT, [FILE], port, objectUrls);
    await vi.waitFor(() => expect(entries()[0]?.status).toBe("ready"));
    const [second] = entries();

    expect(first.attempt.signal.aborted).toBe(true);
    late.resolve(receipt(first.uploadId));
    await late.promise;
    expect(second.fileId).not.toBe(first.uploadId);
    expect(port.discard.mock.calls).toEqual([[first.uploadId]]);
    expect(entries()).toEqual([second]);
  });

  it("retries a stalled upload with the same ID and keeps it when the old attempt answers", async () => {
    vi.useFakeTimers();
    const port = uploadPort();
    const late = Promise.withResolvers<ReturnType<typeof receipt>>();
    port.stage.mockReturnValueOnce(late.promise);
    uploads().stage(AGENT, [FILE], port, objectUrls);
    const [first] = entries();

    await vi.advanceTimersByTimeAsync(UPLOAD_STALL_MS);
    expect(entries()[0].status).toBe("error");
    uploads().retry(AGENT, first.key, port);
    late.resolve(receipt(first.uploadId));
    await late.promise;

    expect(port.stage.mock.calls.map((call) => call[3])).toEqual([first.uploadId, first.uploadId]);
    expect(entries()[0]).toMatchObject({ status: "ready", fileId: first.uploadId });
    expect(port.discard).not.toHaveBeenCalled();
  });

  it("invalidates staged and taken entries while retaining the files for a new upload", async () => {
    const port = uploadPort();
    const image = new File(["image"], "shot.png", { type: "image/png" });
    uploads().stage(AGENT, [image, FILE, FILE], port, objectUrls);
    await vi.waitFor(() => expect(entries().map((entry) => entry.status)).toEqual(["ready", "ready", "ready"]));
    const [first, second, untouched] = entries();
    const taken = uploads().take(AGENT, [first.key]);
    const reason = "Retry to re-upload.";
    uploads().invalidate(AGENT, [first.uploadId, second.uploadId], reason);
    uploads().putBack(AGENT, taken);

    const [firstFailed, secondFailed, survivor] = entries();
    for (const [failed, original] of [[firstFailed, first], [secondFailed, second]]) {
      expect(failed).toMatchObject({
        key: original.key, status: "error", progress: 0, fileId: null, error: reason, previewUrl: original.previewUrl,
      });
      expect(failed.file).toBe(original.file);
      expect(failed.revokePreview).toBe(original.revokePreview);
      expect(failed.uploadId).not.toBe(original.uploadId);
    }
    expect(survivor).toBe(untouched);
    uploads().retry(AGENT, first.key, port);
    await vi.waitFor(() => expect(entries()[0]).toMatchObject({ status: "ready", fileId: firstFailed.uploadId }));
    expect(port.stage.mock.lastCall?.[3]).toBe(firstFailed.uploadId);
  });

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
