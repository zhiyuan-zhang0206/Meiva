import { act, cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MessageDeliveryUnknownError } from "@/lib/transport/api";
import { interactionTimingResetForTest, noteTurnStart } from "@/lib/format/interaction-timing";
import { fakeBrowser } from "@/lib/browser/testing";
import { telemetryTestControl } from "@/lib/telemetry/telemetry";
import { Composer } from "./composer";
import type { Quote } from "@/lib/contracts/types";

import { resetTransport, transport } from "@/test-support/fake-api";
beforeEach(() => {
  resetTransport();
  transport.getCommands.mockImplementation((_agentId?: number | null) => Promise.resolve(commandList));
});

let commandList: { name: string; description: string; instruction_hint: string }[] = [];

const getCommandsMock = transport.getCommands;
beforeEach(() => {
  interactionTimingResetForTest();
  telemetryTestControl.reset();
  getCommandsMock.mockImplementation((_agentId?: number | null) =>
    Promise.resolve(commandList),
  );
});
afterEach(() => {
  cleanup();
  commandList = [];
  getCommandsMock.mockReset();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});
// meiva:note
// The composer reports a failed command fetch to the sink the shell hands in, so every render in
// this file states one; a test that cares reads what it collected.
const diagnostics = { warn: vi.fn<(message: string) => void>(), error: vi.fn<(message: string, cause: unknown) => void>() };
const baseProps = {
  diagnostics,
  onSend: vi.fn(() => Promise.resolve(true)),
  onStop: vi.fn(),
};

function renderComposerTree(
  ui: React.ReactElement,
  { failStorage, wallNow = () => Date.now() }: { failStorage?: "write" | "remove"; wallNow?: () => number } = {},
) {
  const browser = fakeBrowser();
  if (failStorage !== undefined) browser.failStorage("session", failStorage);
  return renderWithProviders(ui, { browser, wallNow });
}

describe("Composer input lifecycle", () => {
  it("locally submits two identical drafts while the first delivery is still waiting", async () => {
    const first = Promise.withResolvers<boolean>();
    const second = Promise.withResolvers<boolean>();
    const onLocalSend = vi.fn<NonNullable<React.ComponentProps<typeof Composer>["onLocalSend"]>>()
      .mockReturnValueOnce(first.promise).mockReturnValueOnce(second.promise);
    const key = vi.spyOn(transport, "newOperationKey");
    key.mockReturnValueOnce("first").mockReturnValueOnce("second");
    renderComposerTree(<Composer {...baseProps} mode="busy" agentId={58} onLocalSend={onLocalSend} />, { wallNow: () => 175_000 });
    const input = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    const submit = () => {
      fireEvent.change(input, { target: { value: "same text" } });
      fireEvent.keyDown(input, { key: "Enter" });
      expect(input.value).toBe("");
    };
    submit();
    submit();
    expect(onLocalSend.mock.calls.map(([r]) => [r.clientMessageId, r.content, r.sentAt])).toEqual([
      ["web-send:first", "same text", 175_000], ["web-send:second", "same text", 175_000],
    ]);
    fireEvent.change(input, { target: { value: "next draft" } });
    await act(async () => { second.resolve(true); first.resolve(false); await first.promise; });
    expect(input.value).toBe("next draft");
  });

  it("keeps optimistic draft and idempotency key in sessionStorage until accepted, then clears them", async () => {
    const delivery = Promise.withResolvers<boolean>();
    const onLocalSend = vi.fn<NonNullable<React.ComponentProps<typeof Composer>["onLocalSend"]>>()
      .mockReturnValueOnce(delivery.promise);
    vi.spyOn(transport, "newOperationKey").mockReturnValueOnce("keep-1");
    renderComposerTree(<Composer {...baseProps} mode="idle" agentId={59} onLocalSend={onLocalSend} />, { wallNow: () => 180_000 });
    const input = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(input, { target: { value: "persist me" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(input.value).toBe("");
    expect(window.sessionStorage.getItem("composer-draft-59")).toBe("persist me");
    expect(window.sessionStorage.getItem("composer-send-attempt-59")).toContain("web-send:keep-1");

    await act(async () => { delivery.resolve(true); await delivery.promise; });
    expect(window.sessionStorage.getItem("composer-draft-59")).toBeNull();
    expect(window.sessionStorage.getItem("composer-send-attempt-59")).toBeNull();
  });

  it("keeps quote and draft in sessionStorage across thread switch while an optimistic send is in flight or failed", async () => {
    const delivery = Promise.withResolvers<boolean>();
    const onLocalSend = vi.fn<NonNullable<React.ComponentProps<typeof Composer>["onLocalSend"]>>()
      .mockReturnValueOnce(delivery.promise);
    vi.spyOn(transport, "newOperationKey").mockReturnValueOnce("quote-1");
    const quote = {
      source_agent_id: 60,
      source_item_id: "5.0",
      author: "Meiva",
      text: "quoted snippet",
    };
    const { rerender } = renderComposerTree(
      <Composer {...baseProps} mode="idle" agentId={60} quoteSelection={{ quote, revision: 1 }} onLocalSend={onLocalSend} />,
      { wallNow: () => 185_000 },
    );
    const input = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(input, { target: { value: "replying to quote" } });
    fireEvent.keyDown(input, { key: "Enter" });
    expect(input.value).toBe("");
    expect(window.sessionStorage.getItem("composer-draft-60")).toBe("replying to quote");
    expect(window.sessionStorage.getItem("composer-quote-60")).toContain("quoted snippet");
    expect(window.sessionStorage.getItem("composer-send-attempt-60")).toContain("web-send:quote-1");

    rerender(<Composer {...baseProps} mode="idle" agentId={61} onLocalSend={onLocalSend} />);
    expect(window.sessionStorage.getItem("composer-draft-60")).toBe("replying to quote");
    expect(window.sessionStorage.getItem("composer-quote-60")).toContain("quoted snippet");

    await act(async () => { delivery.resolve(false); await delivery.promise; });
    expect(window.sessionStorage.getItem("composer-draft-60")).toBe("replying to quote");
    expect(window.sessionStorage.getItem("composer-quote-60")).toContain("quoted snippet");
  });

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
  it("retrying an uncertain send reuses its client message id", async () => {
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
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
    expect(retryId).toBe(firstId);
  });
  it("keeps an unknown draft editable and normal Send reuses its identity", async () => {
    let now = 100;
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
      .mockImplementationOnce((_content, _imageUrls, clientMessageId) =>
        Promise.reject(new MessageDeliveryUnknownError(clientMessageId)),
      )
      .mockResolvedValueOnce(true);
    renderComposerTree(
      <Composer {...baseProps} mode="idle" agentId={7} onSend={onSend} />,
      { wallNow: () => now },
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "uncertain delivery" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    telemetryTestControl.reset();
    now = 150;
    noteTurnStart(7, now);
    expect(telemetryTestControl.bufferSize()).toBe(1);
    expect(
      screen.getByRole<HTMLButtonElement>("button", { name: "Send message" }).disabled,
    ).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).toBe(onSend.mock.calls[0][2]);
    await waitFor(() => expect(ta.value).toBe(""));
    expect(screen.queryByText(/Delivery unconfirmed/)).toBeNull();
  });
  it("keeps the same identity across an ambiguous send and a failed normal retry", async () => {
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
      .mockImplementationOnce((_content, _imageUrls, clientMessageId) =>
        Promise.reject(new MessageDeliveryUnknownError(clientMessageId)),
      )
      .mockResolvedValueOnce(false)
      .mockResolvedValueOnce(true);
    renderComposerTree(<Composer {...baseProps} mode="idle" agentId={7} onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "still ambiguous" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    const clientMessageId = onSend.mock.calls[0][2];
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).toBe(clientMessageId);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    expect(onSend.mock.calls[2][2]).toBe(clientMessageId);
    await waitFor(() => expect(screen.queryByText(/Delivery unconfirmed/)).toBeNull());
  });
  it("gives edited text a new identity after an ambiguous send", async () => {
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
      .mockImplementationOnce((_content, _imageUrls, clientMessageId) =>
        Promise.reject(new MessageDeliveryUnknownError(clientMessageId)),
      )
      .mockResolvedValueOnce(true);
    renderComposerTree(<Composer {...baseProps} mode="idle" agentId={7} onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "old uncertain" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    fireEvent.change(ta, { target: { value: "new explicit message" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).not.toBe(onSend.mock.calls[0][2]);
  });
  it("storage failure falls back to memory without changing retry identity", async () => {
    const agentId = 7071;
    const attemptKey = `composer-send-attempt-${agentId}`;
    const persistentStorage = sessionStorage;
    persistentStorage.setItem(
      attemptKey,
      JSON.stringify({
        signature: JSON.stringify([agentId, "stale body", []]),
        clientMessageId: "stale-client-id",
        agentId,
        content: "stale body",
        fileIds: [],
      }),
    );
    expect(persistentStorage.getItem(attemptKey)).toContain("stale-client-id");
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
      .mockImplementationOnce((_content, _imageUrls, clientMessageId) =>
        Promise.reject(new MessageDeliveryUnknownError(clientMessageId)),
      )
      .mockResolvedValueOnce(true);
    const first = renderComposerTree(
      <Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} />,
      { failStorage: "write" },
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "send despite storage" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    const firstId = onSend.mock.calls[0][2];
    expect(firstId).not.toBe("stale-client-id");
    // meiva:note
    // The page refused the write, so the attempt lives in memory for this page view; the stale copy
    // the server-rendered tab started with is still there.
    // meiva:link ui/web/src/docs/frontend-state/browser-port.md
    expect(sessionStorage.getItem(attemptKey)).toContain("stale-client-id");
    first.unmount();
    renderComposerTree(<Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} />);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).toBe(firstId);
    const restored = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    await waitFor(() => expect(restored.value).toBe(""));
    expect(screen.queryByRole("button", { name: "Sending" })).toBeNull();
  });
  it("successful send keeps an authoritative tombstone when storage removal fails", async () => {
    const agentId = 7072;
    const persistentStorage = sessionStorage;
    const attemptKey = `composer-send-attempt-${agentId}`;
    persistentStorage.setItem(attemptKey, "stale tombstone");
    const onSend = vi.fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>(() => Promise.resolve(true));
    const first = renderComposerTree(
      <Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} />,
      { failStorage: "remove" },
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "sent message" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(ta.value).toBe(""));
    expect(persistentStorage.getItem(attemptKey)).toBeTruthy();
    const firstId = onSend.mock.calls[0][2];
    first.unmount();
    renderComposerTree(<Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} />);
    const restored = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    expect(restored.value).toBe("");
    fireEvent.change(restored, { target: { value: "sent message" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).not.toBe(firstId);
  });
  it("an A send completing after switch to B does not clear B's draft", async () => {
    let resolveSend: (value: boolean) => void = () => undefined;
    const onSend = vi.fn(
      () => new Promise<boolean>((resolve) => { resolveSend = resolve; }),
    );
    const { rerender } = renderComposerTree(
      <Composer {...baseProps} mode="idle" agentId={7} onSend={onSend} />,
    );
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "message for A" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    sessionStorage.setItem("composer-draft-9", "draft for B");
    rerender(<Composer {...baseProps} mode="idle" agentId={9} onSend={onSend} />);
    await waitFor(() => expect(ta.value).toBe("draft for B"));
    resolveSend(true);
    await waitFor(() => expect(screen.queryByRole("button", { name: "Sending" })).toBeNull());
    expect(ta.value).toBe("draft for B");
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
        agentId={7}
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
    expect(transport.stageUploadFile).not.toHaveBeenCalled();
    resolveSend(true);
    await waitFor(() => expect(ta.value).toBe("later edit"));
    expect(screen.queryByRole("button", { name: "Sending" })).toBeNull();
  });
  it("editing a failed draft creates a new client message id", async () => {
    const onSend = vi
      .fn<(content: string, imageUrls: string[], clientMessageId: string) => Promise<boolean>>()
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
    expect((screen.getByRole<HTMLButtonElement>("button")).disabled).toBe(true);
    fireEvent.keyDown(ta, { key: "Enter" });
    await Promise.resolve();
    expect(onSend).not.toHaveBeenCalled();
  });
});


describe("selected quote draft", () => {
  const quote = { source_agent_id: 42, source_item_id: "9.0", author: "Agent #42", created_at: "2026-11-17T09:00:00Z", text: "selected\ncontext" };
  it("keeps a quote and draft through reload, reuses retry identity, and changes identity for a new selection", async () => {
    const browser = fakeBrowser();
    const onSend = vi.fn<(content: string, files: string[], id: string, quote?: Quote) => Promise<boolean>>().mockResolvedValue(false);
    const view = renderWithProviders(<Composer {...baseProps} agentId={42} mode="idle" onSend={onSend} quoteSelection={{quote, revision: 1}} />, { browser, wallNow: () => 0 });
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "explain" } });
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const firstId = onSend.mock.calls[0][2];
    expect(onSend.mock.calls[0][3]).toEqual(quote);
    view.unmount();
    const next = renderWithProviders(<Composer {...baseProps} agentId={42} mode="idle" onSend={onSend} />, { browser, wallNow: () => 0 });
    expect(screen.getByTestId("composer-quote").textContent).toContain("selected");
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("explain");
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(2));
    expect(onSend.mock.calls[1][2]).toBe(firstId);
    next.rerender(<Composer {...baseProps} agentId={42} mode="idle" onSend={onSend} quoteSelection={{quote: {...quote,text:"different"}, revision: 2}} />);
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(3));
    expect(onSend.mock.calls[2][2]).not.toBe(firstId);
  });
  it("preserves a pre-quote release's stored retry identity for an ordinary draft", async () => {
    const browser = fakeBrowser();
    browser.session.write("composer-draft-43", "ordinary retry");
    browser.session.write("composer-send-attempt-43", JSON.stringify({signature:JSON.stringify([43,"ordinary retry",[]]),clientMessageId:"existing-key",agentId:43,content:"ordinary retry",fileIds:[]}));
    const onSend = vi.fn<(_content: string, _files: string[], _id: string, _quote?: Quote) => Promise<boolean>>().mockResolvedValue(false);
    renderWithProviders(<Composer {...baseProps} agentId={43} mode="idle" onSend={onSend} />, {browser,wallNow:()=>0});
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    expect(onSend.mock.calls[0][2]).toBe("existing-key");
  });
  it.each([false, true])("settling A's send after switching to B clears only the submitted quote (replacement=%s)", async (replacement) => {
    const agentId = replacement ? 54 : 55;
    const browser = fakeBrowser();
    const first = {...quote,source_agent_id:agentId,text:"first selection"};
    const second = {...first,text:"new selection while sending"};
    const deferred: {resolve: (value: boolean) => void} = {resolve: () => undefined};
    const onSend = vi.fn(() => new Promise<boolean>((resolve) => {deferred.resolve = resolve;}));
    const view = renderWithProviders(<Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} quoteSelection={{quote:first,revision:1}} />, {browser,wallNow:()=>0});
    fireEvent.change(screen.getByTestId("composer-input"), {target:{value:"explain"}});
    fireEvent.click(screen.getByTestId("composer-send"));
    await waitFor(() => expect(onSend).toHaveBeenCalledTimes(1));
    const selection = replacement ? {quote:second,revision:2} : {quote:first,revision:1};
    if (replacement) view.rerender(<Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} quoteSelection={selection} />);
    view.rerender(<Composer {...baseProps} mode="idle" agentId={agentId + 100} onSend={onSend} quoteSelection={selection} />);
    await act(async () => {deferred.resolve(true); await Promise.resolve();});
    const stored = browser.session.read(`composer-quote-${agentId}`);
    expect(stored.state).toBe(replacement ? "found" : "absent");
    if (stored.state === "found") expect(JSON.parse(stored.value)).toEqual(second);
    view.rerender(<Composer {...baseProps} mode="idle" agentId={agentId} onSend={onSend} quoteSelection={selection} />);
    if (replacement) expect(screen.getByTestId("composer-quote").textContent).toContain(second.text);
    else expect(screen.queryByTestId("composer-quote")).toBeNull();
  });
  it("requires supplemental text and removes only the quote", () => {
    renderWithProviders(<Composer {...baseProps} agentId={42} mode="idle" quoteSelection={{quote,revision: 1}} />, { browser: fakeBrowser(), wallNow: () => 0 });
    const input = screen.getByTestId("composer-input");
    fireEvent.change(input, { target: { value: "" } });
    expect(screen.getByTestId<HTMLButtonElement>("composer-send").disabled).toBe(true);
    fireEvent.change(input, { target: { value: "my draft" } });
    fireEvent.click(screen.getByRole("button", {name:"Remove quote"}));
    expect(screen.queryByTestId("composer-quote")).toBeNull();
    expect(screen.getByTestId<HTMLTextAreaElement>("composer-input").value).toBe("my draft");
  });
});
