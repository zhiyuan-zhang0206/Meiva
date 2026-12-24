import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { createRef } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import { Composer, type ComposerHandle } from "./composer";
import { useLocalSends } from "@/lib/state/local-sends";
import { useStagedUploads } from "@/lib/state/staged-uploads";
import type { HostAttachmentUpload } from "@/lib/transport/host/live";
import type { AgentUuid, ChatQuote, HostQuote, SentFile } from "@/lib/contracts/types";

afterEach(() => {
  cleanup();
  sessionStorage.clear();
  useLocalSends.getState().clear();
  useStagedUploads.getState().clear();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
// meiva:note
// The composer reports a failed command fetch to the sink the shell hands in, so every render in
// this file states one; a test that cares reads what it collected.
const diagnostics = { warn: vi.fn<(message: string) => void>(), error: vi.fn<(message: string, cause: unknown) => void>() };
const hostUploads = {
  stage: vi.fn<(file: File, progress: (pct: number) => void, signal: AbortSignal) => Promise<{
    file_id: string; name: string; size: number; content_type: string;
  }>>(),
  discard: vi.fn(() => Promise.resolve()),
};
const baseProps = {
  diagnostics,
  hostUploads,
  onSend: vi.fn(() => Promise.resolve(true)),
  onStop: vi.fn(),
};

function renderComposerTree(ui: React.ReactElement) {
  return renderWithProviders(ui, { browser: fakeBrowser() });
}

describe("Composer input lifecycle", () => {
  it("send succeeds (returns true) → input cleared", async () => {
    const onSend = vi.fn<(content: string) => Promise<boolean>>(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "hello" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(ta.value).toBe(""));
  });
  it("a failed send returns the text and its files ahead of what was typed since", async () => {
    let resolveSend: (value: boolean) => void = () => undefined;
    const onSend = vi.fn<(content: string, files: readonly SentFile[]) => Promise<boolean>>(
      () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
    );
    const uploads: HostAttachmentUpload = {
      stage: (file) => Promise.resolve({ file_id: "file-1", name: file.name, size: file.size, content_type: file.type }),
      discard: vi.fn(() => Promise.resolve()),
    };
    const address: AgentUuid = "00000000-0000-7000-8000-000000000044";
    renderComposerTree(
      <Composer {...baseProps} mode="idle" draftAddress={address} hostUploads={uploads} onSend={onSend} />,
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.drop(screen.getByTestId("composer"), {
      dataTransfer: { files: [new File(["a"], "a.txt", { type: "text/plain" })], types: ["Files"] },
    });
    await waitFor(() => expect(screen.getByTestId("composer-attachment-card").dataset.status).toBe("ready"));
    fireEvent.change(ta, { target: { value: "first" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    expect(ta.value).toBe("");
    expect(screen.queryByTestId("composer-attachment-card")).toBeNull();
    expect(onSend.mock.calls[0][1].map((file) => file.id)).toEqual(["file-1"]);

    fireEvent.change(ta, { target: { value: "typed later" } });
    await act(async () => { resolveSend(false); await Promise.resolve(); });
    await waitFor(() => expect(ta.value).toBe("first\ntyped later"));
    expect(screen.getByTestId("composer-attachment-card").dataset.status).toBe("ready");
    expect(screen.getByRole("alert")).toBeTruthy();
  });
  it("takes a returned message out again when the host turns out to hold it, unless it was edited", async () => {
    const agent: AgentUuid = "00000000-0000-7000-8000-000000000044";
    const onSend = vi.fn<(content: string, files: readonly SentFile[], id: string) => Promise<boolean>>().mockResolvedValue(false);
    renderComposerTree(<Composer {...baseProps} mode="idle" draftAddress={agent} onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    const failToSend = async (text: string) => {
      fireEvent.change(ta, { target: { value: text } });
      fireEvent.click(screen.getByRole("button", { name: "Send message" }));
      await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
      return onSend.mock.calls.at(-1)?.[2] ?? "";
    };
    const arrive = (id: string) => act(() => useLocalSends.getState().arrived(agent, new Set([id])));

    arrive(await failToSend("taken after all"));
    expect(ta.value).toBe("");
    expect(screen.queryByRole("alert")).toBeNull();

    const edited = await failToSend("then changed");
    fireEvent.change(ta, { target: { value: "then changed, with more" } });
    arrive(edited);
    expect(ta.value).toBe("then changed, with more");
    expect(screen.queryByRole("alert")).toBeNull();
    useLocalSends.getState().clear();
  });

  it("sends a returned message again under its own id until it is changed", async () => {
    const onSend = vi
      .fn<(content: string, files: readonly SentFile[], clientMessageId: string) => Promise<boolean>>()
      .mockResolvedValue(false);
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "uncertain delivery" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(ta.value).toBe("uncertain delivery"));
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(ta.value).toBe("uncertain delivery"));
    fireEvent.change(ta, { target: { value: "uncertain delivery, reworded" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    const [first, again, reworded] = onSend.mock.calls.map((call) => call[2]);
    expect(first).not.toBe("");
    expect(again).toBe(first);
    expect(reworded).not.toBe(first);
  });
  it("whitespace-only input → does not trigger onSend (button also disabled)", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "   \n  " } });
    expect(screen.getByTestId<HTMLButtonElement>("composer-send").disabled).toBe(true);
    fireEvent.keyDown(ta, { key: "Enter" });
    await Promise.resolve();
    expect(onSend).not.toHaveBeenCalled();
  });
});


describe("selected quote draft", () => {
  const address: AgentUuid = "00000000-0000-7000-8000-000000000042";
  const quote: HostQuote = { source_agent_id: address, source_role: "assistant", source_item_id: "9.0", author: "Agent", created_at: "2026-11-17T09:00:00Z", text: "selected\ncontext" };
  const handle = createRef<ComposerHandle>();
  const at = { draftAddress: address, quoteAddress: address, ref: handle };
  const choose = (selected: ChatQuote) => act(() => handle.current?.quote(selected));
  const send = (text: string) => {
    fireEvent.change(screen.getByTestId("composer-input"), { target: { value: text } });
    fireEvent.click(screen.getByTestId("composer-send"));
  };
  it("keeps the quote and draft through reload and sends the current quote on each click", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn<(content: string, files: readonly SentFile[], id: string, quote?: ChatQuote) => Promise<boolean>>().mockResolvedValue(false);
    const view = renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    choose(quote);
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "explain" } });
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const firstId = onSend.mock.calls[0][2];
    expect(onSend.mock.calls[0][3]).toEqual(quote);
    await waitFor(() => expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain"));
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).toBe(firstId);
    expect(onSend.mock.calls[1][3]).toEqual(quote);
    choose({ ...quote, text: "different" });
    await waitFor(() => expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain"));
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    expect(onSend.mock.calls[2][3]).toEqual({ ...quote, text: "different" });
    view.unmount();
    renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    expect(screen.getByTestId("composer-quote").textContent).toContain("different");
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain");
  });
  it("clears the submitted quote after a successful send", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn(() => Promise.resolve(true));
    renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    choose(quote);
    fireEvent.change(screen.getByTestId("composer-input"), { target: { value: "explain" } });
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.queryByTestId("composer-quote")).toBeNull());
    expect(browser.session.read(`composer-quote-${address}`).state).toBe("absent");
  });
  it("stays empty when the page is loaded again after a send", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn(() => Promise.resolve(true));
    const view = renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    choose(quote);
    send("explain");
    await act(() => Promise.resolve());
    view.unmount();
    renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    expect(screen.queryByTestId("composer-quote")).toBeNull();
  });
  it("sends a quote with one message only, also while its file is still uploading", async () => {
    const onSend = vi.fn<(content: string, files: readonly SentFile[], id: string, quote?: ChatQuote) => Promise<boolean>>(
      () => new Promise<boolean>(() => undefined),
    );
    const uploads: HostAttachmentUpload = { stage: () => new Promise(() => undefined), discard: () => Promise.resolve() };
    renderComposerTree(<Composer {...baseProps} {...at} mode="idle" hostUploads={uploads} onSend={onSend} />);
    choose(quote);
    fireEvent.drop(screen.getByTestId("composer"), {
      dataTransfer: { files: [new File(["a"], "a.txt", { type: "text/plain" })], types: ["Files"] },
    });
    await waitFor(() => expect(screen.getByTestId("composer-attachment-card").dataset.status).toBe("uploading"));
    send("first");
    expect(screen.queryByTestId("composer-quote")).toBeNull();
    send("second");
    expect(onSend.mock.calls.map((call) => call[3])).toEqual([quote, undefined]);
  });
  it("requires supplemental text and removes only the quote", () => {
    renderComposerTree(<Composer {...baseProps} {...at} mode="idle" />);
    choose(quote);
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.getByTestId<HTMLButtonElement>("composer-send").disabled).toBe(true);
    fireEvent.change(input, { target: { value: "my draft" } });
    fireEvent.click(screen.getByRole("button", {name:"Remove quote"}));
    expect(screen.queryByTestId("composer-quote")).toBeNull();
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("my draft");
  });
});
