import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AgentUuid } from "@/lib/contracts/types";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import { Composer } from "./composer";

const stagedId1 = "a".repeat(32);
const stagedId2 = "b".repeat(32);
const address: AgentUuid = "00000000-0000-7000-8000-000000000007";
const otherAddress: AgentUuid = "00000000-0000-7000-8000-000000000009";

interface Staged { file_id: string; name: string; size: number; content_type: string }
type Stage = (file: File, progress: (pct: number) => void, signal: AbortSignal, id?: string) => Promise<Staged>;

const hostUploads = {
  stage: vi.fn<Stage>(),
  discard: vi.fn<(id: string) => Promise<void>>(),
};

beforeEach(() => {
  hostUploads.stage.mockReset();
  hostUploads.discard.mockReset();
  hostUploads.discard.mockResolvedValue(undefined);
});
afterEach(() => {
  cleanup();
  useStagedUploads.getState().clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

const diagnostics = {
  warn: vi.fn<(message: string) => void>(),
  error: vi.fn<(message: string, cause: unknown) => void>(),
};
const baseProps = {
  diagnostics,
  hostUploads,
  onSend: vi.fn(() => Promise.resolve(true)),
  onStop: vi.fn(),
  draftAddress: address,
};

function renderComposer(ui: React.ReactElement) {
  return renderWithProviders(ui);
}

function renderComposerAt(draftAddress: AgentUuid) {
  renderComposer(<Composer {...baseProps} mode="idle" draftAddress={draftAddress} />);
  return screen.getByTestId<HTMLTextAreaElement>("composer-input");
}

describe("Composer staged attachments", () => {
  const imageFile = () => new File([new Uint8Array([1, 2, 3])], "shot.png", { type: "image/png" });
  const textFile = () => new File(["hello"], "notes.txt", { type: "text/plain" });

  it("stages dropped images and non-image files into the attachment strip", async () => {
    hostUploads.stage
      .mockResolvedValueOnce({ file_id: stagedId1, name: "shot.png", size: 3, content_type: "image/png" })
      .mockResolvedValueOnce({ file_id: stagedId2, name: "notes.txt", size: 5, content_type: "text/plain" });
    renderComposer(<Composer {...baseProps} mode="idle" />);
    fireEvent.drop(screen.getByTestId("composer"), {
      dataTransfer: { files: [imageFile(), textFile()], types: ["Files"] },
    });
    await waitFor(() => expect(hostUploads.stage).toHaveBeenCalledTimes(2));
    expect(screen.getByTestId("composer-attachments")).toBeTruthy();
    expect(screen.getByText("notes.txt")).toBeTruthy();
    await waitFor(() =>
      expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send message" }).disabled).toBe(
        false,
      ),
    );
  });

  it("keeps a conversation's upload across an unmount and revokes its preview when the session ends", async () => {
    let signal: AbortSignal | undefined;
    hostUploads.stage.mockImplementation((_file, _progress, current) => {
      signal = current;
      return new Promise<Staged>(() => undefined);
    });
    const first = renderComposer(<Composer {...baseProps} mode="idle" />);
    fireEvent.paste(screen.getByTestId("composer-input"), { clipboardData: { files: [imageFile()], types: ["Files"] } });
    await screen.findByTestId("composer-attachments");
    first.unmount();
    expect(signal?.aborted).toBe(false);
    expect(first.browser.actions.revokedUrls).toEqual([]);

    renderComposer(<Composer {...baseProps} mode="idle" />);
    expect(screen.getByTestId("composer-attachment-card").getAttribute("data-status")).toBe("uploading");
    act(() => useStagedUploads.getState().clear());
    expect(signal?.aborted).toBe(true);
    expect(first.browser.actions.createdUrls).toHaveLength(1);
    expect(first.browser.actions.revokedUrls).toEqual(first.browser.actions.createdUrls);
    expect(screen.queryByTestId("composer-attachment-card")).toBeNull();
  });

  it("hands a failed send's files to the next composer when its own has gone", async () => {
    hostUploads.stage.mockResolvedValue({ file_id: stagedId1, name: "notes.txt", size: 5, content_type: "text/plain" });
    let finish: ((ok: boolean) => void) | undefined;
    const onSend = vi.fn(() => new Promise<boolean>((resolve) => { finish = resolve; }));
    const first = renderComposer(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    fireEvent.paste(screen.getByTestId("composer-input"), { clipboardData: { files: [textFile()], types: ["Files"] } });
    await waitFor(() =>
      expect(screen.getByTestId("composer-attachment-card").getAttribute("data-status")).toBe("ready"));
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    first.unmount();
    await act(async () => { finish?.(false); await Promise.resolve(); });

    renderComposer(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    await waitFor(() =>
      expect(screen.getByTestId("composer-attachment-card").getAttribute("data-status")).toBe("ready"));
    expect(hostUploads.discard).not.toHaveBeenCalled();
  });

  it("aborts an in-flight stage on remove and discards a ready staged file on remove", async () => {
    let capturedSignal: AbortSignal | undefined;
    let callCount = 0;
    hostUploads.stage.mockImplementation((_file, _progress, signal) => {
      callCount += 1;
      if (callCount === 1) {
        capturedSignal = signal;
        return new Promise<Staged>(() => undefined);
      }
      return Promise.resolve({ file_id: stagedId2, name: "notes.txt", size: 5, content_type: "text/plain" });
    });
    renderComposer(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.paste(ta, { clipboardData: { files: [imageFile(), textFile()], types: ["Files"] } });
    await waitFor(() => expect(hostUploads.stage).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: "Remove shot.png" }));
    expect(capturedSignal?.aborted).toBe(true);
    await waitFor(() =>
      expect(screen.getByTestId("composer-attachment-card").getAttribute("data-status")).toBe(
        "ready",
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    expect(hostUploads.discard).toHaveBeenCalledWith(stagedId2);
  });

  it("disables Send while a stage is uploading or failed, and retries a failed stage", async () => {
    hostUploads.stage
      .mockRejectedValueOnce(new Error("network glitch"))
      .mockResolvedValueOnce({ file_id: stagedId1, name: "notes.txt", size: 5, content_type: "text/plain" });
    renderComposer(<Composer {...baseProps} mode="idle" />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "please check" } });
    fireEvent.paste(ta, { clipboardData: { files: [textFile()], types: ["Files"] } });
    const retryBtn = await screen.findByRole("button", { name: "Retry notes.txt" });
    const sendBtn = screen.getByRole<HTMLButtonElement>("button", { name: "Send message" });
    expect(sendBtn.disabled).toBe(true);
    fireEvent.click(retryBtn);
    await waitFor(() => expect(hostUploads.stage).toHaveBeenCalledTimes(2));
    expect(hostUploads.stage.mock.calls[1][0]).toBe(hostUploads.stage.mock.calls[0][0]);
    const uploadId = hostUploads.stage.mock.calls[0][3];
    expect(typeof uploadId).toBe("string");
    expect(hostUploads.stage.mock.calls[1][3]).toBe(uploadId);
    await waitFor(() => expect(sendBtn.disabled).toBe(false));
  });

  it("sends staged file IDs with the text and keeps Stop usable when busy", async () => {
    const onStop = vi.fn();
    const onSend = vi.fn(() => Promise.resolve(true));
    hostUploads.stage.mockResolvedValueOnce({ file_id: stagedId1, name: "notes.txt", size: 5, content_type: "text/plain" });
    renderComposer(<Composer {...baseProps} mode="busy" onSend={onSend} onStop={onStop} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "review notes" } });
    fireEvent.paste(ta, { clipboardData: { files: [textFile()], types: ["Files"] } });
    await waitFor(() =>
      expect(screen.getByRole<HTMLButtonElement>("button", { name: "Send message" }).disabled).toBe(
        false,
      ),
    );
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() =>
      expect(onSend).toHaveBeenCalledWith(
        "review notes", [expect.objectContaining({ id: stagedId1 })], expect.any(String), undefined,
      ),
    );
    await waitFor(() => expect(ta.value).toBe(""));
    expect(screen.queryByTestId("composer-attachment-card")).toBeNull();
    const stopBtn = screen.getByRole<HTMLButtonElement>("button", { name: "Stop current turn" });
    expect(stopBtn.disabled).toBe(false);
    fireEvent.click(stopBtn);
    expect(onStop).toHaveBeenCalledTimes(1);
  });
});

describe("Composer sessionStorage draft persistence", () => {
  beforeEach(() => {
    sessionStorage.clear();
  });
  const draftKey = (id: AgentUuid) => `composer-draft-${id}`;
  it("restores the draft from sessionStorage on mount", () => {
    sessionStorage.setItem(draftKey(address), "hello agent 7");
    const ta = renderComposerAt(address);
    expect(ta.value).toBe("hello agent 7");
  });
  it("saves the draft to sessionStorage as the user types", () => {
    const ta = renderComposerAt(address);
    fireEvent.change(ta, { target: { value: "draft text" } });
    expect(sessionStorage.getItem(draftKey(address))).toBe("draft text");
  });
  it("keeps drafts of different conversations apart", () => {
    sessionStorage.setItem(draftKey(otherAddress), "for agent 9");
    const ta = renderComposerAt(address);
    fireEvent.change(ta, { target: { value: "for agent 7" } });
    expect(sessionStorage.getItem(draftKey(otherAddress))).toBe("for agent 9");
  });
  it("clears the draft on a successful send", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposer(<Composer {...baseProps} mode="idle" draftAddress={address} onSend={onSend} />);
    const ta = screen.getByTestId("composer-input");
    fireEvent.change(ta, { target: { value: "send this" } });
    expect(sessionStorage.getItem(draftKey(address))).toBe("send this");
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    await waitFor(() => expect(sessionStorage.getItem(draftKey(address))).toBeNull());
  });
  it("does NOT clear the draft on a failed send", async () => {
    const onSend = vi.fn(() => Promise.resolve(false));
    renderComposer(<Composer {...baseProps} mode="idle" draftAddress={address} onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "failed send" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    expect(ta.value).toBe("failed send");
    expect(sessionStorage.getItem(draftKey(address))).toBe("failed send");
  });
});
