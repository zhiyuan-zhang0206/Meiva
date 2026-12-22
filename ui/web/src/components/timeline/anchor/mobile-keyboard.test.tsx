import { screen } from "@testing-library/react";
import { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import { pinnedShellHeight } from "@/lib/browser/viewport";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import type { OlderLoadOrigin } from "@/lib/timeline/timeline-plan";
import { ChatMarkdownMock, ScrollAreaMock, cleanupTimelineTest, makeItem, render, timelineLayout } from "../view/timeline-test-mock";
vi.mock("@/components/content/markdown", () => ({ ChatMarkdown: ChatMarkdownMock }));
vi.mock("@/components/ui/scroll-area", () => ({ ScrollArea: ScrollAreaMock }));
import { TimelineView } from "..";
afterEach(() => {
  vi.restoreAllMocks();
  cleanupTimelineTest();
});

// meiva:note
// A phone keyboard over a real timeline: it shrinks the timeline viewport and gives the height back.
// A reader on the tail stays on it both ways, with the last row above the dock and no arrow; a reader
// in history keeps their row. Android resizes the layout viewport natively; on WebKit the shell takes
// the height `pinnedShellHeight` decides (`VisualViewportHeightSync` applies it). The composer slot
// pads for the Home Indicator only while the keyboard is down.
// meiva:link ui/web/src/docs/mobile-and-tablet-ux.md
const SCREEN = 844;
const WITH_KEYBOARD = 480;
const SLOT = 75;
const HOME_INDICATOR = 10;
const PENDING_STRIP = 43;
const ROW = 80;

const rows = (count: number): BackendTimelineItem[] => Array.from({ length: count }, (_, index) =>
  makeItem({ item_id: `${index + 1}.0`, kind: "assistant_message", payload: `reply ${index + 1}` }));

type Platform = "Android" | "iOS";
// meiva:note
// A closing keyboard clamps the position. The browser may report that as a scroll event before or
// after the timeline has seen its new height.
type FirstEvent = "resize" | "scroll";

function phone(platform: Platform, options: { count: number; older: boolean; first?: FirstEvent }) {
  const browser = fakeBrowser({ media: { "(pointer: coarse)": true } });
  const model = timelineLayout({ viewportHeight: SCREEN - SLOT - HOME_INDICATOR, rowHeight: ROW });
  const readerLoads = vi.fn();
  // meiva:note
  // The cold fill of a short first page lands one older row per page, as the backend would.
  function Phone() {
    const [items, setItems] = useState(() => rows(options.count));
    const loadOlder = (origin: OlderLoadOrigin) => {
      if (origin === "reader") readerLoads();
      else setItems((now) => [makeItem({ item_id: `0.${50 - now.length}`, kind: "assistant_message", payload: "older" }), ...now]);
    };
    return (
      <TimelineView items={items} bottomOverlayHeight={PENDING_STRIP} hasMoreOlder={options.older} onLoadOlder={loadOlder} />
    );
  }
  render(<Phone />, { browser });
  const lastId = `${options.count}.0`;
  const show = (height: number) => {
    const pinned = platform === "iOS" ? pinnedShellHeight({ layoutHeight: SCREEN, visual: { height, scale: 1 } }) : height;
    const shell = pinned ?? SCREEN;
    const indicator = shell === SCREEN ? HOME_INDICATOR : 0;
    model.setViewportHeight(shell - SLOT - indicator);
    if (options.first === "scroll") {
      model.echo();
      model.resize();
    } else {
      model.resize();
      model.echo();
    }
  };
  return {
    ...model,
    readerLoads,
    openKeyboard: () => { show(WITH_KEYBOARD); },
    closeKeyboard: () => { show(SCREEN); },
    // meiva:note
    // How far the last row's bottom edge sits above the dock's top edge.
    clearance: () => model.viewport().clientHeight - PENDING_STRIP - (model.rowTop(lastId) + ROW),
  };
}
const arrow = () => screen.queryByTestId("scroll-to-bottom");

describe.each<Platform>(["Android", "iOS"])("the %s keyboard over the timeline", (platform) => {
  describe.each<{ name: string; count: number; older: boolean }>([
    { name: "a long conversation with older history above", count: 30, older: true },
    { name: "a long conversation from its first message", count: 30, older: false },
    { name: "a short conversation with older history above", count: 3, older: true },
    { name: "a short conversation from its first message", count: 5, older: false },
  ])("$name", ({ count, older }) => {
    it.each<FirstEvent>(["resize", "scroll"])("stays on the tail when the %s event comes first", (first) => {
      const view = phone(platform, { count, older, first });
      const resting = view.clearance();
      expect(resting).toBeGreaterThanOrEqual(0);
      expect(view.top()).toBe(view.naturalEnd());

      for (let round = 0; round < 2; round += 1) {
        view.openKeyboard();
        expect(view.top()).toBe(view.naturalEnd());
        expect(view.clearance()).toBeGreaterThanOrEqual(0);
        expect(arrow()).toBeNull();
        view.closeKeyboard();
        expect(view.top()).toBe(view.naturalEnd());
        expect(view.clearance()).toBe(resting);
        expect(arrow()).toBeNull();
      }
      expect(view.readerLoads).not.toHaveBeenCalled();
    });
  });

  it.each([true, false])("keeps a reader in history on their row (older history above: %s)", (older) => {
    const view = phone(platform, { count: 30, older });
    view.scrollTo(view.naturalEnd() - 900);
    const row = view.rowTop("20.0");
    view.openKeyboard();
    expect(view.rowTop("20.0")).toBe(row);
    view.closeKeyboard();
    expect(view.rowTop("20.0")).toBe(row);
    expect(arrow()).not.toBeNull();

    view.scrollTo(view.max());
    expect(view.clearance()).toBeGreaterThanOrEqual(0);
    expect(arrow()).toBeNull();
  });
});
