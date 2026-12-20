import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import { Composer } from "./composer";
import type { AgentUuid, ChatQuote, HostQuote } from "@/lib/contracts/types";

afterEach(() => {
  cleanup();
  sessionStorage.clear();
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
  it("send fails (returns false) → input preserved, no lost user text (H2 fix)", async () => {
    const onSend = vi.fn<(content: string) => Promise<boolean>>(() => Promise.resolve(false));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "important draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    expect(ta.value).toBe("important draft");
  });
  it("mode='busy' send fails (returns false) → input preserved (busy goes through the same submit path; failure branch must be covered)", async () => {
    const onSend = vi.fn<(content: string) => Promise<boolean>>(() => Promise.resolve(false));
    renderComposerTree(<Composer {...baseProps} mode="busy" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "queued draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalled());
    expect(ta.value).toBe("queued draft");
  });
  it("during sending the button is disabled, repeated clicks fire onSend only once (issue 6 dedup guard)", async () => {
    const deferred: { resolve: (v: boolean) => void } = {
      resolve: () => undefined,
    };
    const onSend = vi.fn<(content: string) => Promise<boolean>>(
      () => new Promise<boolean>((resolve) => { deferred.resolve = resolve; }),
    );
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "first" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => {
      const btn = screen.getByRole<HTMLButtonElement>("button", { name: "Sending" });
      expect(btn.disabled).toBe(true);
    });
    const sendingBtn = screen.getByRole("button", { name: "Sending" });
    fireEvent.click(sendingBtn);
    fireEvent.click(sendingBtn);
    expect(onSend).toHaveBeenCalledTimes(1);
    deferred.resolve(true);
    await waitFor(() => expect(ta.value).toBe(""));
  });
  it("each click sends with a fresh client message id", async () => {
    const onSend = vi
      .fn<(content: string, fileIds: string[], clientMessageId: string) => Promise<boolean>>()
      .mockResolvedValueOnce(false)
      .mockResolvedValueOnce(true);
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "uncertain delivery" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByRole("button", { name: "Send message" })).toBeTruthy());
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    const firstId = onSend.mock.calls[0][2];
    const retryId = onSend.mock.calls[1][2];
    expect(firstId).toEqual(expect.any(String));
    expect(firstId.length).toBeGreaterThan(0);
    expect(retryId).not.toBe(firstId);
  });
  it("keeps edits typed while a send is in flight and still refuses attachments", async () => {
    let resolveSend: (value: boolean) => void = () => undefined;
    const onSend = vi.fn(
      () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
    );
    renderComposerTree(
      <Composer
        {...baseProps}
        mode="idle"
        onSend={onSend}
      />,
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "original snapshot" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await screen.findByRole("button", { name: "Sending" });

    // meiva:note
    // The textarea stays editable mid-flight: `readOnly` here would tear down an
    // Android IME connection and silently drop the next voice-input commit.
    // meiva:link ui/web/src/docs/frontend-components/frontend-components.md
    fireEvent.change(ta, { target: { value: "later edit" } });
    expect(ta.value).toBe("later edit");
    const image = new File(["png"], "later.png", { type: "image/png" });
    fireEvent.drop(screen.getByTestId("composer"), {
      dataTransfer: { files: [image], types: ["Files"] },
    });
    expect(hostUploads.stage).not.toHaveBeenCalled();
    resolveSend(true);
    await waitFor(() => expect(ta.value).toBe("later edit"));
    expect(screen.queryByRole("button", { name: "Sending" })).toBeNull();
  });
  it("editing a failed draft creates a new client message id", async () => {
    const onSend = vi
      .fn<(content: string, fileIds: string[], clientMessageId: string) => Promise<boolean>>()
      .mockResolvedValue(false);
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "first draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    fireEvent.change(ta, { target: { value: "changed draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).not.toBe(onSend.mock.calls[0][2]);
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
  const at = { draftAddress: address, quoteAddress: address };
  it("keeps the quote and draft through reload and sends the current quote on each click", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn<(content: string, files: string[], id: string, quote?: ChatQuote) => Promise<boolean>>().mockResolvedValue(false);
    const view = renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} quoteSelection={{quote, revision: 1}} />, { browser });
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "explain" } });
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const firstId = onSend.mock.calls[0][2];
    expect(onSend.mock.calls[0][3]).toEqual(quote);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).not.toBe(firstId);
    expect(onSend.mock.calls[1][3]).toEqual(quote);
    view.rerender(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} quoteSelection={{quote: {...quote,text:"different"}, revision: 2}} />);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    expect(onSend.mock.calls[2][3]).toEqual({ ...quote, text: "different" });
    view.unmount();
    renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} />, { browser });
    expect(screen.getByTestId("composer-quote").textContent).toContain("different");
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain");
  });
  it("ignores a selection quoted from another conversation", () => {
    const other: HostQuote = { ...quote, source_agent_id: "00000000-0000-7000-8000-000000000043" };
    renderComposerTree(<Composer {...baseProps} {...at} mode="idle" quoteSelection={{quote: other, revision: 1}} />);
    expect(screen.queryByTestId("composer-quote")).toBeNull();
  });
  it("clears the submitted quote after a successful send", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn(() => Promise.resolve(true));
    renderWithProviders(<Composer {...baseProps} {...at} mode="idle" onSend={onSend} quoteSelection={{quote, revision: 1}} />, { browser });
    fireEvent.change(screen.getByTestId("composer-input"), { target: { value: "explain" } });
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(screen.queryByTestId("composer-quote")).toBeNull());
    expect(browser.session.read(`composer-quote-${address}`).state).toBe("absent");
  });
  it("requires supplemental text and removes only the quote", () => {
    renderComposerTree(<Composer {...baseProps} {...at} mode="idle" quoteSelection={{quote,revision: 1}} />);
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.getByTestId<HTMLButtonElement>("composer-send").disabled).toBe(true);
    fireEvent.change(input, { target: { value: "my draft" } });
    fireEvent.click(screen.getByRole("button", {name:"Remove quote"}));
    expect(screen.queryByTestId("composer-quote")).toBeNull();
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("my draft");
  });
});
