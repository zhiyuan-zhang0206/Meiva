// meiva:note
// The composer's keydown handler and the shared Textarea mobile/autofill primitives:
// 1. Keydown leaves Shift+Enter, touch keyboards, and IME composition to the textarea.
// 2. Coarse-pointer fields keep >= 16px (`pointer-coarse:text-base`) even when a caller supplies
//    `text-xs`, preventing iOS/iPadOS auto-zoom on focus.
// 3. Non-credential fields suppress Password/Credit-Card/Address autofill sheets by default, while
//    explicit credential fields (`username`, `current-password`, `new-password`, `one-time-code`)
//    keep password-manager integration intact.
// meiva:link ui/web/src/docs/frontend-components/enter-to-send.md
// meiva:link ui/web/src/docs/mobile-and-tablet-ux.md

import { cleanup, render, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { Textarea } from "@/components/ui/textarea";
import {
  handleComposerKeyDown,
  type ComposerKeyDown,
} from "./composer-helpers";

afterEach(cleanup);

type Options = Parameters<typeof handleComposerKeyDown>[1];

function opts(overrides: Partial<Options> = {}): Options {
  return {
    ac: null,
    offeredSuggestion: null,
    composerLocked: false,
    suggestions: null,
    replyIndex: 0,
    mode: "idle",
    coarsePointer: false,
    acceptSuggestion: () => undefined,
    onCycleSuggestion: () => undefined,
    submit: () => undefined,
    ...overrides,
  };
}

function keyDown(init: Partial<ComposerKeyDown> = {}) {
  const state = { prevented: false };
  const event: ComposerKeyDown = {
    key: "Enter",
    shiftKey: false,
    ctrlKey: false,
    altKey: false,
    metaKey: false,
    keyCode: 13,
    nativeEvent: { isComposing: false },
    preventDefault: () => {
      state.prevented = true;
    },
    ...init,
  };
  return { event, state };
}

describe("handleComposerKeyDown", () => {
  it("Enter sends on a mouse or trackpad", () => {
    const submit = vi.fn();
    const { event, state } = keyDown();
    handleComposerKeyDown(event, opts({ submit }));
    expect(submit).toHaveBeenCalledTimes(1);
    expect(state.prevented).toBe(true);
  });

  it("Shift+Enter is left to the textarea", () => {
    const submit = vi.fn();
    const { event, state } = keyDown({ shiftKey: true });
    handleComposerKeyDown(event, opts({ submit }));
    expect(submit).not.toHaveBeenCalled();
    expect(state.prevented).toBe(false);
  });

  it("a touch keyboard leaves Enter to the textarea too", () => {
    const submit = vi.fn();
    const { event, state } = keyDown();
    handleComposerKeyDown(event, opts({ submit, coarsePointer: true }));
    expect(submit).not.toHaveBeenCalled();
    expect(state.prevented).toBe(false);
  });

  it("an input method keeps its Enter", () => {
    const submit = vi.fn();
    const { event, state } = keyDown({ nativeEvent: { isComposing: true } });
    handleComposerKeyDown(event, opts({ submit }));
    expect(submit).not.toHaveBeenCalled();
    expect(state.prevented).toBe(false);
  });
});

describe("Textarea mobile and autofill contract", () => {
  it("keeps coarse-pointer 16px classes and non-credential autofill suppression even when className overrides text size", () => {
    render(<Textarea aria-label="Prompt" className="text-xs" />);
    const el = screen.getByLabelText("Prompt");
    const tokens = el.className.split(" ");
    expect(tokens).toContain("text-xs");
    expect(tokens).toContain("pointer-coarse:text-base");
    expect(tokens).toContain("md:pointer-coarse:text-base");
    expect(el.getAttribute("autocomplete")).toBe("off");
    expect(el.getAttribute("data-form-type")).toBe("other");
    expect(el.getAttribute("data-1p-ignore")).toBe("");
    expect(el.getAttribute("data-lpignore")).toBe("true");
  });
});
