import { cleanup, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, describe, expect, it, vi } from "vitest";
import { pressEnter } from "@/test-support/enter-key";
import { Composer } from "./composer";

afterEach(() => {
  cleanup();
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

function renderComposerTree(ui: React.ReactElement) {
  return renderWithProviders(ui);
}

describe("Composer reply suggestion", () => {
  const SUGGESTION = "Yes, go ahead and deploy.";

  function input(): HTMLTextAreaElement {
    return screen.getByTestId<HTMLTextAreaElement>("composer-input");
  }
  it("browses numbered candidates in the placeholder and sends only the accepted text", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} suggestions={["Use A.", "Use B.", "Use C.", "Use D."]} />);
    expect(input().placeholder).toBe("[1/4] Use A.");
    fireEvent.keyDown(input(), { key: "Enter" });
    expect(onSend).not.toHaveBeenCalled();
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(input().placeholder).toBe("[2/4] Use B.");
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(input().placeholder).toBe("[3/4] Use C.");
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(input().placeholder).toBe("[4/4] Use D.");
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(input().placeholder).toBe("[4/4] Use D.");
    fireEvent.keyDown(input(), { key: "ArrowUp" });
    expect(input().placeholder).toBe("[3/4] Use C.");
    fireEvent.keyDown(input(), { key: "ArrowDown" });
    expect(input().placeholder).toBe("[4/4] Use D.");
    expect(input().value).toBe("");
    fireEvent.keyDown(input(), { key: "ArrowRight" });
    await waitFor(() => expect(input().value).toBe("Use D."));
    expect(input().selectionStart).toBe("Use D.".length);
    expect(input().selectionEnd).toBe("Use D.".length);
    fireEvent.keyDown(input(), { key: "Enter" });
    await waitFor(() => expect(onSend).toHaveBeenCalledWith("Use D.", [], expect.any(String), undefined));
    await waitFor(() => expect(input().value).toBe(""));
    expect(input().placeholder).toBe("Send a message");
    expect(fireEvent.keyDown(input(), { key: "ArrowRight" })).toBe(true);
    expect(input().value).toBe("");
  });
  it("Tab accepts the suggestion as a draft without sending it", async () => {
    renderComposerTree(<Composer {...baseProps} mode="idle" suggestions={[SUGGESTION]} />);
    expect(fireEvent.keyDown(input(), { key: "Tab" })).toBe(false);
    await waitFor(() => {
      expect(input().value).toBe(SUGGESTION);
    });
  });
  it("ArrowRight in a non-empty input moves the caret as usual", () => {
    renderComposerTree(<Composer {...baseProps} mode="idle" suggestions={[SUGGESTION]} />);
    fireEvent.change(input(), { target: { value: "draft" } });
    const notPrevented = fireEvent.keyDown(input(), { key: "ArrowRight" });
    expect(notPrevented).toBe(true);
    expect(input().value).toBe("draft");
  });
});

describe("Composer button mode dispatch", () => {
  it("mode='busy' + non-empty input → click triggers onSend (goes through inbound queue, doesn't stop turn)", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    const onStop = vi.fn();
    renderComposerTree(<Composer {...baseProps} mode="busy" onSend={onSend} onStop={onStop} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "draft" } });
    fireEvent.click(screen.getByRole("button", { name: "Send message" }));
    await Promise.resolve();
    await Promise.resolve();
    expect(onSend).toHaveBeenCalledWith("draft", [], expect.any(String), undefined);
    expect(onStop).not.toHaveBeenCalled();
  });
  it("mode='busy' + empty input → click triggers onStop (cancel path)", () => {
    const onStop = vi.fn();
    renderComposerTree(<Composer {...baseProps} mode="busy" onStop={onStop} />);
    fireEvent.click(screen.getByRole("button", { name: "Stop current turn" }));
    expect(onStop).toHaveBeenCalled();
  });
  it("mode='busy' + whitespace-only → button still stop (empty after trim; guards against .trim() being silently dropped, flipping to send)", () => {
    renderComposerTree(<Composer {...baseProps} mode="busy" />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "   \n  " } });
    expect(screen.getByTestId("composer-send").getAttribute("aria-label")).toBe("Stop current turn");
  });
  it("mode='disabled' → button disabled, neither onSend nor onStop fires", () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    const onStop = vi.fn();
    renderComposerTree(<Composer {...baseProps} mode="disabled" onSend={onSend} onStop={onStop} />);
    const btn = screen.getByTestId<HTMLButtonElement>("composer-send");
    expect(btn.disabled).toBe(true);
    fireEvent.click(btn);
    expect(onSend).not.toHaveBeenCalled();
    expect(onStop).not.toHaveBeenCalled();
  });
});

describe("Composer Enter / IME / Shift+Enter", () => {
  it("plain Enter → triggers action (onSend when idle)", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "msg" } });
    fireEvent.keyDown(ta, { key: "Enter" });
    await Promise.resolve();
    await Promise.resolve();
    expect(onSend).toHaveBeenCalledWith("msg", [], expect.any(String), undefined);
  });
  it("mode='busy' + empty input → Enter no-op (nothing to send, also not stop)", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    const onStop = vi.fn();
    renderComposerTree(<Composer {...baseProps} mode="busy" onSend={onSend} onStop={onStop} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.keyDown(ta, { key: "Enter" });
    await Promise.resolve();
    expect(onSend).not.toHaveBeenCalled();
    expect(onStop).not.toHaveBeenCalled();
  });
  it("IME composing (isComposing=true) → Enter does not trigger (CJK pinyin must be protected)", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "\u4f60\u597d" } });
    fireEvent.keyDown(ta, { key: "Enter", isComposing: true });
    await Promise.resolve();
    expect(onSend).not.toHaveBeenCalled();
  });
  it("Shift+Enter breaks the line at the caret and keeps the draft", async () => {
    const onSend = vi.fn(() => Promise.resolve(true));
    renderComposerTree(<Composer {...baseProps} mode="idle" onSend={onSend} />);
    const ta = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(ta, { target: { value: "firstsecond" } });
    ta.setSelectionRange(5, 5);
    pressEnter(ta, { shiftKey: true });
    await Promise.resolve();
    expect(ta.value).toBe("first\nsecond");
    expect(ta.selectionStart).toBe(6);
    expect(onSend).not.toHaveBeenCalled();
  });
});
