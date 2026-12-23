// A touch keyboard has no Shift key to reach a newline, so Enter must not send.
// meiva:link ui/web/src/docs/frontend-components/enter-to-send.md

import { describe, expect, it, vi } from "vitest";

import {
  handleComposerKeyDown,
  type ComposerKeyDown,
} from "./composer-helpers";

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
  it("a touch keyboard leaves Enter to the textarea too", () => {
    const submit = vi.fn();
    const { event, state } = keyDown();
    handleComposerKeyDown(event, opts({ submit, coarsePointer: true }));
    expect(submit).not.toHaveBeenCalled();
    expect(state.prevented).toBe(false);
  });
});
