import { notifyManager, QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";

import { renderWithBrowser, type BrowserRenderOptions } from "@/test-support/render";
import { memo, useState, type ReactElement, type ReactNode } from "react";
import { onTestFinished } from "vitest";

import { DEFAULT_RIDE_CLOCK, RIDE_MAX_MS, RideClockProvider, type RideClock } from "../anchor/ride";

import { createLazyChunk, type LazyChunk } from "@/components/content/lazy-chunk";
import { ChatMarkdownRendererProvider } from "@/components/content/markdown";
import type { ChatMarkdownRenderer } from "@/components/content/chat-markdown/markdown-renderer";
import { PythonCodeHighlighterProvider } from "@/components/content/python-code";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { TIMELINE_WINDOW_LIMITS, TimelineWindowLimitsProvider, type TimelineWindowLimits } from "../model/use-timeline-window";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { transport } from "@/lib/transport/tests/fake-api";

notifyManager.setScheduler((cb) => {
  cb();
});
const pendingHighlighter = createLazyChunk({
  name: "timeline-test-highlighter",
  importModule: () => new Promise<never>(() => undefined),
});

export const timelineQueryClient = new QueryClient({
  defaultOptions: {
    queries: {
      retry: false,
      staleTime: Infinity,
      gcTime: Infinity,
      refetchOnWindowFocus: false,
    },
  },
});

function realWallNow(): number {
  return Date.now();
}

let activeRideClock: RideClock = DEFAULT_RIDE_CLOCK;
const proxyRideClock: RideClock = {
  frame: (callback) => activeRideClock.frame(callback),
  cancel: (id) => activeRideClock.cancel(id),
  now: () => activeRideClock.now(),
};

const MockChatMarkdownRenderer = memo(function MockChatMarkdownRenderer({ content }: { content: string }) {
  return <div data-testid="chat-markdown">{content}</div>;
});

const mockMarkdownChunk: LazyChunk<typeof ChatMarkdownRenderer> = {
  peek: () => MockChatMarkdownRenderer,
  load: () => Promise.resolve(MockChatMarkdownRenderer),
  preload: () => Promise.resolve(),
};

function TimelineQueryWrapper({ children }: { children: ReactNode }) {
  // One limits value per mount, so a re-render with identical props stays a no-op for the view.
  const [limits] = useState(windowLimitsView);
  return (
    <WallClockProvider wallNow={realWallNow}>
      <RideClockProvider value={proxyRideClock}>
        <QueryClientProvider client={timelineQueryClient}>
          <ApiProvider api={transport}>
            <TimelineWindowLimitsProvider value={limits}>
              <PythonCodeHighlighterProvider value={pendingHighlighter}>
                {children}
              </PythonCodeHighlighterProvider>
            </TimelineWindowLimitsProvider>
          </ApiProvider>
        </QueryClientProvider>
      </RideClockProvider>
    </WallClockProvider>
  );
}

function TimelineMockMarkdownWrapper({ children }: { children: ReactNode }) {
  return (
    <TimelineQueryWrapper>
      <ChatMarkdownRendererProvider value={mockMarkdownChunk}>
        {children}
      </ChatMarkdownRendererProvider>
    </TimelineQueryWrapper>
  );
}

export function render(ui: ReactElement, options?: BrowserRenderOptions) {
  return renderWithBrowser(ui, { wrapper: TimelineQueryWrapper, ...options });
}

export function renderTimeline(ui: ReactElement, options?: BrowserRenderOptions) {
  return renderWithBrowser(ui, { wrapper: TimelineMockMarkdownWrapper, ...options });
}

// meiva:note
// The window limits the next render uses: a test lowers one so a short history exercises the
// window; a limit it does not set keeps the app's value.
export const windowLimits = new Map<keyof TimelineWindowLimits, number>();

function windowLimitsView(): TimelineWindowLimits {
  const view = {} as TimelineWindowLimits;
  for (const key of Object.keys(TIMELINE_WINDOW_LIMITS) as (keyof TimelineWindowLimits)[]) {
    const value = windowLimits.get(key) ?? TIMELINE_WINDOW_LIMITS[key];
    Object.defineProperty(view, key, {
      get() {
        windowLimitsState.reads += 1;
        return value;
      },
      enumerable: true,
    });
  }
  return view;
}

// meiva:note
// Counts reads of the window limits: every TimelineView render reads them.
export const windowLimitsState = {
  reads: 0,
};

export function ChatMarkdownMock({ content }: { content: string }) {
  return <div data-testid="chat-markdown">{content}</div>;
}

export function ScrollAreaMock({
  children,
  className,
  viewportClassName,
  scrollbarClassName: _scrollbarClassName,
  viewportRef,
  viewportTestId,
  onScrollCapture,
  ...rest
}: {
  children: React.ReactNode;
  className?: string;
  viewportClassName?: string;
  scrollbarClassName?: string;
  viewportRef?: React.Ref<HTMLDivElement>;
  viewportTestId?: string;
  onScrollCapture?: React.UIEventHandler<HTMLDivElement>;
  "data-activity-scroll"?: string;
  "data-turn-scroll"?: string;
}) {
  const isActivity = rest["data-activity-scroll"] === "true";
  const isTurnScroll = rest["data-turn-scroll"] === "true";
  return (
    <div
      data-testid={isActivity ? "activity-scroll-area" : isTurnScroll ? "turn-scroll-area" : "scroll-area"}
      data-activity-scroll={rest["data-activity-scroll"]}
      data-turn-scroll={rest["data-turn-scroll"]}
      onScrollCapture={onScrollCapture}
      className={className}
    >
      <div
        ref={viewportRef}
        data-testid={
          viewportTestId ??
          (isActivity ? "activity-scroll-viewport" : isTurnScroll ? "turn-scroll-viewport" : "scroll-viewport")
        }
        data-slot="scroll-area-viewport"
        className={viewportClassName}
      >
        {children}
      </div>
      {!isActivity && !isTurnScroll ? (
        <div data-slot="scroll-area-scrollbar"><div data-slot="scroll-area-thumb" data-testid="scrollbar-thumb" /></div>
      ) : null}
    </div>
  );
}

export function cleanupTimelineTest() {
  cleanup();
  windowLimits.clear();
  activeRideClock = DEFAULT_RIDE_CLOCK;
}

export function makeItem(
  overrides: Partial<BackendTimelineItem> & Pick<BackendTimelineItem, "kind" | "payload">,
): BackendTimelineItem {
  return {
    item_id: overrides.item_id ?? "1.0",
    kind: overrides.kind,
    status: overrides.status,
    turn_id: overrides.turn_id,
    parent_item_id: overrides.parent_item_id,
    note_type: overrides.note_type,
    note_harness: overrides.note_harness,
    input_sender_alias: overrides.input_sender_alias,
    tool_name: overrides.tool_name,
    tool_use_id: overrides.tool_use_id,
    tool_is_error: overrides.tool_is_error,
    payload: overrides.payload,
    source: overrides.source ?? null,
    created_at: "created_at" in overrides ? (overrides.created_at ?? null) : "2026-05-15T12:00:00Z",
    started_at: overrides.started_at,
    ended_at: overrides.ended_at,
    inbound_id: overrides.inbound_id ?? null,
    show_timestamp: overrides.show_timestamp ?? true,
    reply_mode: overrides.reply_mode,
    non_human_wake: overrides.non_human_wake,
    explicit_visibility: overrides.explicit_visibility,
    partial: overrides.partial,
    interrupted: overrides.interrupted,
    reasoning_tokens: overrides.reasoning_tokens,
    images: overrides.images ?? null,
    image_dimensions: overrides.image_dimensions ?? null,
    markdown_image_dimensions: overrides.markdown_image_dimensions ?? null,
    files: overrides.files ?? null,
    image_captions: overrides.image_captions ?? null,
    sdk_calls: overrides.sdk_calls,
  };
}

export function revealCollapsedCards() {
  for (const btn of screen.queryAllByTestId("turn-toggle")) {
    if (btn.getAttribute("data-expanded") === "false" || btn.getAttribute("aria-expanded") === "false") {
      fireEvent.click(btn);
    }
  }
  for (const btn of screen.queryAllByTestId("card-toggle")) {
    if (btn.getAttribute("data-expanded") === "false") fireEvent.click(btn);
  }
}

// meiva:note
// A layout model for the timeline viewport, since the test DOM lays nothing out. Every element
// under the main viewport gets a height and a position derived from the DOM itself:
// - `.timeline-item` rows are `rowHeight` tall (default 80), a turn header 40, spacers and
//   overlay slack and the runway their inline height. Any other element is as tall as its children;
// - the log has the 52px bar-clear top padding and 24px bottom padding, `space-y-3` / `space-y-1`
//   add their gaps between in-flow children;
// - the column starts at the viewport's top edge.
// scrollTop clamps to the scroll range, the arrow's ride waits for `finishSmooth` (its frames and
// clock are the model's), and every ResizeObserver is delivered on `resize()` with the model's heights.
export interface TimelineLayoutOptions {
  viewportHeight?: number;
  devicePixelRatio?: number;
  rowHeight?: number | ((row: HTMLElement) => number | undefined);
  // meiva:note
  // Height of any element the model should not derive (return undefined to derive it).
  height?: (element: HTMLElement) => number | undefined;
}

const LOG_PAD_TOP = 52;
const LOG_PAD_BOTTOM = 24;

export function timelineLayout(options: TimelineLayoutOptions = {}) {
  let viewportHeight = options.viewportHeight ?? 600;
  let top = 0;
  const rideFrames = new Map<number, () => void>();
  let rideFrameId = 0;
  let rideNow = 0;
  const previousRideClock = activeRideClock;
  activeRideClock = {
    frame: (callback) => { rideFrameId += 1; rideFrames.set(rideFrameId, callback); return rideFrameId; },
    cancel: (id) => { rideFrames.delete(id); },
    now: () => rideNow,
  };
  onTestFinished(() => { activeRideClock = previousRideClock; });
  const writes: number[] = [];
  const observers: { callback: ResizeObserverCallback; targets: Set<Element>; instance: ResizeObserver }[] = [];

  const isViewport = (el: Element) => el.getAttribute("data-slot") === "scroll-area-viewport";
  const viewportOf = (el: HTMLElement) => el.closest<HTMLElement>('[data-slot="scroll-area-viewport"]');
  const inFlow = (el: Element): el is HTMLElement =>
    el instanceof HTMLElement &&
    !el.hidden &&
    !(el.className && /\bsr-only\b/.test(el.className)) &&
    !(el.hasAttribute("style") && el.style.display === "none");
  const gapOf = (el: HTMLElement) => {
    const cls = el.className;
    return !cls ? 0 : /\bspace-y-3\b/.test(cls) ? 12 : /\bspace-y-1\b/.test(cls) ? 4 : 0;
  };
  const isLog = (el: HTMLElement) => el.getAttribute("role") === "log";

  const leafHeight = (el: HTMLElement): number | undefined => {
    const custom = options.height?.(el);
    if (custom !== undefined) return custom;
    if (
      el.hasAttribute("data-timeline-overlay-slack") ||
      el.hasAttribute("data-timeline-runway") ||
      el.hasAttribute("data-timeline-spacer")
    ) {
      return Number.parseFloat(el.style.height) || 0;
    }
    if (el.classList.contains("timeline-item")) {
      const row = typeof options.rowHeight === "function" ? options.rowHeight(el) : options.rowHeight;
      return row ?? 80;
    }
    if (el.hasAttribute("data-turn-header")) return 40;
    return undefined;
  };

  const heightOf = (el: HTMLElement, memo: Map<Element, number>): number => {
    const known = memo.get(el);
    if (known !== undefined) return known;
    let height = leafHeight(el);
    if (height === undefined) {
      const gap = gapOf(el);
      let sum = 0;
      let count = 0;
      for (const child of el.children) {
        if (!inFlow(child)) continue;
        sum += heightOf(child, memo) + (count > 0 ? gap : 0);
        count += 1;
      }
      height = sum + (isLog(el) ? LOG_PAD_TOP + LOG_PAD_BOTTOM : 0);
    }
    memo.set(el, height);
    return height;
  };

  const columnHeight = (vp: HTMLElement, memo: Map<Element, number>) => {
    let sum = 0;
    for (const child of vp.children) if (inFlow(child)) sum += heightOf(child, memo);
    return sum;
  };

  // meiva:note
  // Position of an element in the viewport's scroll space.
  const docTop = (el: HTMLElement, vp: HTMLElement, memo: Map<Element, number>): number => {
    if (el === vp) return 0;
    const parent = el.parentElement;
    if (!parent) return 0;
    if (parent === vp) {
      let y = 0;
      for (const sibling of vp.children) {
        if (sibling === el) break;
        if (inFlow(sibling)) y += heightOf(sibling, memo);
      }
      return y;
    }
    let y = docTop(parent, vp, memo) + (isLog(parent) ? LOG_PAD_TOP : 0);
    const gap = gapOf(parent);
    for (const sibling of parent.children) {
      if (sibling === el) break;
      if (!inFlow(sibling)) continue;
      y += heightOf(sibling, memo) + gap;
    }
    return y;
  };

  const scrollHeightOf = (vp: HTMLElement, memo = new Map<Element, number>()) =>
    Math.max(viewportHeight, columnHeight(vp, memo));
  // meiva:note
  // At a native device scale the browser snaps the scroll range to physical pixels, while
  // CSSOM exposes scrollHeight and clientHeight as whole CSS pixels.
  const dpr = options.devicePixelRatio;
  const cssomHeight = (height: number) => dpr === undefined ? height : Math.round(height);
  const snap = (value: number) => dpr === undefined ? value : Math.round(value * dpr) / dpr;
  const maxTop = (vp: HTMLElement, memo?: Map<Element, number>) =>
    Math.max(0, snap(scrollHeightOf(vp, memo)) - snap(viewportHeight));
  const clamp = (vp: HTMLElement, value: number, memo?: Map<Element, number>) =>
    Math.min(Math.max(0, snap(value)), maxTop(vp, memo));

  const descriptor = (key: string) => {
    for (let proto: object | null = HTMLElement.prototype; proto; proto = Object.getPrototypeOf(proto) as object | null) {
      const found = Object.getOwnPropertyDescriptor(proto, key);
      if (found) return found;
    }
    throw new Error(`no ${key}`);
  };
  const getter = (key: string): ((this: Element) => number) => {
    const found = descriptor(key);
    return function (this: Element) { return Reflect.apply(Reflect.get(found, "get") as (this: Element) => number, this, []); };
  };
  const setter = (key: string): ((this: Element, value: number) => void) => {
    const found = descriptor(key);
    return function (this: Element, value: number) { Reflect.apply(Reflect.get(found, "set") as (this: Element, value: number) => void, this, [value]); };
  };
  const original = {
    scrollTop: { get: getter("scrollTop"), set: setter("scrollTop") },
    scrollHeight: { get: getter("scrollHeight") },
    clientHeight: { get: getter("clientHeight") },
    offsetHeight: { get: getter("offsetHeight") },
    rect: descriptor("getBoundingClientRect").value as (this: Element) => DOMRect,
    scrollTo: descriptor("scrollTo").value as (this: Element, ...args: unknown[]) => void,
  };
  const box = (y: number, height: number): DOMRect =>
    ({ top: y, bottom: y + height, height, left: 0, right: 800, width: 800, x: 0, y, toJSON: () => ({}) });

  // meiva:note
  // Installed as own properties of HTMLElement.prototype and removed when the test finishes: a
  // spied inherited getter survives `vi.restoreAllMocks()` and would leak the model into later tests.
  const shadowed = new Map<string, PropertyDescriptor | undefined>();
  const install = (key: string, value: PropertyDescriptor) => {
    if (!shadowed.has(key)) shadowed.set(key, Object.getOwnPropertyDescriptor(HTMLElement.prototype, key));
    Object.defineProperty(HTMLElement.prototype, key, { configurable: true, ...value });
  };
  onTestFinished(() => {
    for (const [key, previous] of shadowed) {
      if (previous) Object.defineProperty(HTMLElement.prototype, key, previous);
      else Reflect.deleteProperty(HTMLElement.prototype, key);
    }
  });
  install("scrollTop", {
    get(this: HTMLElement) {
      if (!isViewport(this)) return original.scrollTop.get.call(this);
      // meiva:note
      // A browser clamps the position as soon as the scroll range shrinks under it.
      top = clamp(this, top);
      return top;
    },
    set(this: HTMLElement, value: number) {
      if (!isViewport(this)) {
        original.scrollTop.set.call(this, value);
        return;
      }
      writes.push(value);
      top = clamp(this, value);
    },
  });
  install("scrollHeight", {
    get(this: HTMLElement) {
      return isViewport(this) ? cssomHeight(scrollHeightOf(this)) : original.scrollHeight.get.call(this);
    },
  });
  install("clientHeight", {
    get(this: HTMLElement) {
      if (isViewport(this)) return cssomHeight(viewportHeight);
      return viewportOf(this) ? cssomHeight(heightOf(this, new Map())) : original.clientHeight.get.call(this);
    },
  });
  install("offsetHeight", {
    get(this: HTMLElement) {
      if (isViewport(this)) return cssomHeight(viewportHeight);
      return viewportOf(this) ? cssomHeight(heightOf(this, new Map())) : original.offsetHeight.get.call(this);
    },
  });
  install("getBoundingClientRect", {
    writable: true,
    value(this: HTMLElement) {
      if (isViewport(this)) return box(0, viewportHeight);
      const vp = viewportOf(this);
      if (!vp) return original.rect.call(this);
      const memo = new Map<Element, number>();
      top = clamp(vp, top, memo);
      return box(docTop(this, vp, memo) - top, heightOf(this, memo));
    },
  });
  install("scrollTo", {
    writable: true,
    value(this: HTMLElement, ...args: unknown[]) {
      if (!isViewport(this)) {
        original.scrollTo.call(this, ...args);
        return;
      }
      const [first] = args;
      const target = typeof first === "object" && first !== null ? (first as ScrollToOptions).top : (args[1] as number | undefined);
      if (target === undefined) return;
      top = clamp(this, target);
    },
  });

  const previousResizeObserver = globalThis.ResizeObserver;
  onTestFinished(() => { globalThis.ResizeObserver = previousResizeObserver; });
  globalThis.ResizeObserver = class {
    private readonly record: (typeof observers)[number];
    constructor(callback: ResizeObserverCallback) {
      this.record = { callback, targets: new Set(), instance: this };
      observers.push(this.record);
    }
    observe(target: Element) { this.record.targets.add(target); }
    unobserve(target: Element) { this.record.targets.delete(target); }
    disconnect() { this.record.targets.clear(); }
    takeRecords() { return []; }
  };

  const viewport = () => {
    const node = document.querySelector<HTMLElement>('[data-slot="scroll-area-viewport"]');
    if (!node) throw new Error("timeline viewport is not mounted");
    return node;
  };
  const fire = (vp: HTMLElement) => vp.dispatchEvent(new Event("scroll"));
  const rowNode = (itemId: string) => viewport().querySelector<HTMLElement>(
    `.timeline-item[data-item-id="${CSS.escape(itemId)}"], [data-turn-id][data-item-id="${CSS.escape(itemId)}"]`,
  );

  const naturalEnd = () => {
    const vp = viewport();
    const content = vp.querySelector<HTMLElement>('[role="log"]');
    const slack = vp.querySelector<HTMLElement>("[data-timeline-overlay-slack]");
    const memo = new Map<Element, number>();
    const slackHeight = slack ? heightOf(slack, memo) : 0;
    return content ? Math.max(0, docTop(content, vp, memo) + heightOf(content, memo) + slackHeight - viewportHeight) : 0;
  };

  return {
    viewport,
    // meiva:note
    // Every scrollTop write since the last `writes.length = 0`.
    writes,
    top: () => viewport().scrollTop,
    max: () => maxTop(viewport()),
    scrollHeight: () => scrollHeightOf(viewport()),
    // meiva:note
    // The scroll offset at which the content's last row clears the slack below the log: the tail.
    naturalEnd,
    // meiva:note
    // The height of the slack below the log.
    slack: () => Number.parseFloat(viewport().querySelector<HTMLElement>("[data-timeline-overlay-slack]")?.style.height ?? "") || 0,
    // meiva:note
    // A row's top edge relative to the viewport top.
    rowTop: (itemId: string) => {
      const node = rowNode(itemId);
      if (!node) throw new Error(`row ${itemId} is not mounted`);
      return node.getBoundingClientRect().top;
    },
    rowNode,
    setViewportHeight: (height: number) => { viewportHeight = height; },
    // meiva:note
    // The reader scrolls to a position (the browser's scroll event follows).
    scrollTo: (next: number) => {
      const vp = viewport();
      act(() => {
        top = clamp(vp, next);
        fire(vp);
      });
    },
    // meiva:note
    // The position moves without a scroll event yet (a smooth wheel mid-animation).
    drift: (next: number) => { top = clamp(viewport(), next); },
    // meiva:note
    // A scroll event at the current position (the browser echoing a programmatic write).
    echo: () => { act(() => { fire(viewport()); }); },
    wheel: (deltaY: number) => {
      const vp = viewport();
      const event = new WheelEvent("wheel", { deltaY, bubbles: true, cancelable: true });
      act(() => {
        vp.dispatchEvent(event);
        if (!event.defaultPrevented) {
          top = clamp(vp, top + deltaY);
          fire(vp);
        }
      });
      return event;
    },
    touchStart: (clientY = 300, clientX = 100) => {
      act(() => { fireEvent.touchStart(viewport(), { touches: [{ clientX, clientY }] }); });
    },
    touchMove: (clientY: number, clientX = 100) => {
      act(() => { fireEvent.touchMove(viewport(), { touches: [{ clientX, clientY }] }); });
    },
    touchEnd: () => { act(() => { fireEvent.touchEnd(viewport(), { touches: [] }); }); },
    // meiva:note
    // Deliver every ResizeObserver with the model's current heights.
    resize: () => {
      act(() => {
        for (const { callback, targets, instance } of [...observers]) {
          const live = [...targets].filter((target) => target.isConnected);
          if (live.length === 0) continue;
          callback(live.map((target) => {
            const height = target instanceof HTMLElement ? target.offsetHeight : 0;
            return { target, borderBoxSize: [{ blockSize: height, inlineSize: 800 }], contentRect: box(0, height) } as unknown as ResizeObserverEntry;
          }), instance);
        }
      });
    },
    // meiva:note
    // Where a running ride is heading (the live natural end), or null when no ride runs.
    smoothTarget: () => (rideFrames.size > 0 ? naturalEnd() : null),
    // meiva:note
    // One frame of the ride, `ms` after the previous one.
    rideStep: (ms: number) => {
      act(() => {
        rideNow += ms;
        const pending = [...rideFrames];
        rideFrames.clear();
        for (const [, callback] of pending) callback();
      });
    },
    // meiva:note
    // The ride's deadline passes: its last frame lands on the end, then the browser echoes the write.
    finishSmooth: () => {
      const vp = viewport();
      act(() => {
        rideNow += RIDE_MAX_MS;
        while (rideFrames.size > 0) {
          const pending = [...rideFrames];
          rideFrames.clear();
          for (const [, callback] of pending) callback();
        }
        fire(vp);
      });
    },
  };
}
