// ScrollArea: the CSP nonce reaches Radix's injected style, and the thumb follows the viewport.

import { act, cleanup, fireEvent, render } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { NonceProvider } from "@/lib/auth/nonce-context";
import { ScrollArea } from "./scroll-area";

const defaultResizeObserver = globalThis.ResizeObserver;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  globalThis.ResizeObserver = defaultResizeObserver;
});

function renderScrollArea() {
  render(
    <ScrollArea>
      <div>content</div>
    </ScrollArea>,
  );
  const root = document.querySelector('[data-slot="scroll-area"]');
  expect(root).toBeInstanceOf(HTMLElement);
  return root as HTMLElement;
}

function mockScrollableGeometry() {
  const observations: {
    callback: ResizeObserverCallback;
    observer: ResizeObserver;
    target: Element;
  }[] = [];

  class ControlledResizeObserver implements ResizeObserver {
    constructor(private readonly callback: ResizeObserverCallback) {}
    disconnect() {
      for (let index = observations.length - 1; index >= 0; index -= 1) {
        if (observations[index].observer === this) observations.splice(index, 1);
      }
    }
    observe(target: Element) {
      observations.push({ callback: this.callback, observer: this, target });
    }
    unobserve(target: Element) {
      const index = observations.findIndex(
        (observation) => observation.observer === this && observation.target === target,
      );
      if (index >= 0) observations.splice(index, 1);
    }
  }

  globalThis.ResizeObserver = ControlledResizeObserver;

  return () => {
    act(() => {
      for (const { callback, observer, target } of observations) {
        callback([{ target } as ResizeObserverEntry], observer);
      }
      vi.advanceTimersByTime(30);
    });
  };
}

// meiva:note
// jsdom has no layout: every element reports 0 for its own geometry, so Radix never
// sees overflow and never mounts a thumb. Give the elements this test rendered the
// numbers a 100px viewport over 400px of content has — on the elements themselves,
// not on a prototype shared with the rest of the process.
function defineScrollableGeometry() {
  const viewport = document.querySelector('[data-slot="scroll-area-viewport"]');
  const track = document.querySelector('[data-slot="scroll-area-scrollbar"]');
  expect(viewport).toBeInstanceOf(HTMLElement);
  expect(track).toBeInstanceOf(HTMLElement);
  Object.defineProperty(viewport, "scrollHeight", { configurable: true, value: 400 });
  Object.defineProperty(viewport, "clientHeight", { configurable: true, value: 100 });
  Object.defineProperty(viewport, "offsetHeight", { configurable: true, value: 100 });
  Object.defineProperty(track, "clientHeight", { configurable: true, value: 100 });
}

describe("ScrollArea", () => {
  it("forwards the page nonce to Radix's injected scrollbar style", () => {
    render(
      <NonceProvider value="request-nonce">
        <ScrollArea>
          <div>content</div>
        </ScrollArea>
      </NonceProvider>,
    );

    const style = document.querySelector('[data-slot="scroll-area"]')?.querySelector("style");
    expect(style?.getAttribute("nonce")).toBe("request-nonce");
  });

  it("repositions the thumb on EVERY viewport scroll event, mid-gesture", () => {
    // Regression: the thumb froze for the whole
    // scroll gesture and only jumped at the next discrete event, because the
    // position update depended on Radix's internal rAF polling loop (absent
    // from the deployed bundle). ScrollArea now positions the thumb from the
    // viewport's own scroll events, so a second event inside the same gesture
    // must move the thumb again.
    vi.useFakeTimers();
    const flushResizeObservers = mockScrollableGeometry();
    renderScrollArea();

    const viewport = document.querySelector('[data-slot="scroll-area-viewport"]');

    // Element-level metrics (set BEFORE the resize flush so Radix's own size
    // measurement agrees with ours): content 400 over a 100px viewport on a
    // 100px track. Radix derives a 25px thumb (100 * 100/400); mirror that in
    // the thumb's own offsetHeight below so every writer computes the same
    // travel (100 - 25 = 75) and the same translate.
    defineScrollableGeometry();
    Object.defineProperty(viewport, "scrollTop", { configurable: true, writable: true, value: 0 });
    flushResizeObservers();

    const thumb = document.querySelector('[data-slot="scroll-area-thumb"]');
    expect(thumb).toBeInstanceOf(HTMLElement);
    Object.defineProperty(thumb, "offsetHeight", { configurable: true, value: 25 });

    viewport!.scrollTop = 100;
    fireEvent.scroll(viewport as HTMLElement);
    expect((thumb as HTMLElement).style.transform).toBe("translate3d(0, 25px, 0)");

    // A second scroll event in the same gesture (no idle gap) must move the
    // thumb again — the case that froze without the direct scroll listener.
    viewport!.scrollTop = 200;
    fireEvent.scroll(viewport as HTMLElement);
    expect((thumb as HTMLElement).style.transform).toBe("translate3d(0, 50px, 0)");
  });
});
