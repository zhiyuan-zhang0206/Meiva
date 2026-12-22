import { createElement, useRef } from "react";
import { act, cleanup, screen } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fakeBrowser } from "@/lib/browser/testing";
import type { BackendTimelineItem } from "@/lib/contracts/types";
import { renderWithBrowser } from "@/test-support/render";
import {
  QUOTE_POPOVER_ESTIMATED_HEIGHT,
  QUOTE_POPOVER_ESTIMATED_WIDTH,
  quoteFromRange,
  quotePopoverPlacement,
  QuoteSelection,
} from "./quote";

afterEach(cleanup);

function makeRect(left: number, top: number, right: number, bottom: number): DOMRect {
  return {
    x: left,
    y: top,
    left,
    top,
    right,
    bottom,
    width: right - left,
    height: bottom - top,
    toJSON: () => ({}),
  };
}

function makeRectList(rects: DOMRect[]): DOMRectList {
  return Object.assign([...rects], {
    item: (index: number) => rects[index] ?? null,
  });
}

const item: BackendTimelineItem = {
  item_id: "4.0", kind: "assistant_message", payload: "hello exact\nselection", source: null,
  created_at: "2026-11-17T10:00:00Z", inbound_id: null, source_message_id: "durable-message",
  source_block_idx: 0, show_timestamp: true, reply_mode: "naive",
};
function fixture() {
  const root = document.createElement("div");
  root.innerHTML = '<div class="timeline-item" data-item-id="4.0"><div data-quote-body>hello exact\nselection</div></div><div class="timeline-item" data-item-id="5.0"><div data-quote-body>other message</div></div><textarea>draft</textarea>';
  const text = root.querySelector("[data-quote-body]")!.firstChild!;
  const range = document.createRange(); range.setStart(text, 6); range.setEnd(text, text.textContent!.length);
  return { root, range };
}
describe("selected text quotes", () => {
  it("retains exact selected text and durable provenance", () => {
    const { root, range } = fixture();
    expect(quoteFromRange(range, root, [item], 12)).toMatchObject({ text: "exact\nselection", source_agent_id: 12, author: "Agent", source_message_id: "durable-message", source_block_idx: 0 });
  });
  it("quotes a marker body fragment with stable provenance while excluding its title", () => {
    const { root, range } = fixture();
    const marker: BackendTimelineItem = { ...item, kind: "system_note", source: "system_note", source_message_id: "durable-marker" };
    root.querySelector(".timeline-item")!.insertAdjacentHTML("afterbegin", "<button>Error title</button>");
    expect(quoteFromRange(range, root, [marker], 12)).toMatchObject({ text: "exact\nselection", source_message_id: "durable-marker", source_block_idx: 0 });
    range.selectNodeContents(root.querySelector("button")!);
    expect(quoteFromRange(range, root, [marker], 12)).toBeNull();
  });
  it("omits ordered list prefixes when quoting an inline phrase inside one list item", () => {
    const root = document.createElement("div");
    root.innerHTML = '<div class="timeline-item" data-item-id="4.0"><div data-quote-body><ol><li>first item summary</li><li>per-unit 1.0x and 2.5x lock single-seed <code>seed = 42</code> conclusions into three-seed statistical standard. continuing next step.</li></ol></div></div>';
    const secondItem = root.querySelector("li:nth-child(2)")!;
    const tailText = secondItem.childNodes[2];
    const target = "three-seed statistical standard";
    const startOffset = tailText.textContent!.indexOf(target);

    const inlineRange = document.createRange();
    inlineRange.setStart(tailText, startOffset);
    inlineRange.setEnd(tailText, startOffset + target.length);
    expect(quoteFromRange(inlineRange, root, [item], 12)?.text).toBe(target);

    const fullItemRange = document.createRange();
    fullItemRange.selectNodeContents(secondItem);
    expect(quoteFromRange(fullItemRange, root, [item], 12)?.text).toBe(
      "2. per-unit 1.0x and 2.5x lock single-seed `seed = 42` conclusions into three-seed statistical standard. continuing next step.",
    );

    const crossItemRange = document.createRange();
    crossItemRange.setStart(root.querySelector("li:nth-child(1)")!.firstChild!, 6);
    crossItemRange.setEnd(secondItem.firstChild!, 8);
    expect(quoteFromRange(crossItemRange, root, [item], 12)?.text).toBe("1. item summary\n2. per-unit");
  });
  it("rejects cross-message, input and partial ranges", () => {
    const { root, range } = fixture();
    expect(quoteFromRange(range, root, [{ ...item, partial: true }], 12)).toBeNull();
    expect(quoteFromRange(range, root, [{ ...item, source_message_id: null }], 12)?.text).toBe("exact\nselection");
    range.setEnd(root.querySelectorAll("[data-quote-body]")[1].firstChild!, 3);
    expect(quoteFromRange(range, root, [item], 12)).toBeNull();
    range.selectNodeContents(root.querySelector("textarea")!);
    expect(quoteFromRange(range, root, [item], 12)).toBeNull();
  });
});

describe("quotePopoverPlacement", () => {
  const frame = makeRect(100, 50, 700, 450);
  const viewport = { frame, topInset: 36, bottomInset: 80 };
  const lines = (...rects: DOMRect[]) => ({
    getClientRects: () => makeRectList(rects),
    getBoundingClientRect: () => makeRect(0, 0, 0, 0),
  });

  it("anchors at the bottom-right of the last selected character, ignoring empty trailing rects", () => {
    const firstLine = makeRect(420, 120, 680, 142);
    const secondLine = makeRect(140, 146, 290, 168);
    const trailingZero = makeRect(290, 168, 290, 168);
    expect(quotePopoverPlacement(lines(firstLine, secondLine, trailingZero), viewport)).toEqual({ left: 194, top: 124 });
  });

  it("falls back to the bounding rect when the range reports no line rects", () => {
    const range = { getBoundingClientRect: () => makeRect(180, 110, 260, 132) };
    expect(quotePopoverPlacement(range, viewport)).toEqual({ left: 164, top: 88 });
  });

  it("clamps inside the right edge and above the composer dock, using the measured menu size", () => {
    const atLineEnd = lines(makeRect(520, 300, 696, 330));
    expect(quotePopoverPlacement(atLineEnd, viewport)).toEqual({
      left: 600 - QUOTE_POPOVER_ESTIMATED_WIDTH - 8,
      top: 400 - 80 - QUOTE_POPOVER_ESTIMATED_HEIGHT - 6,
    });
    expect(quotePopoverPlacement(atLineEnd, viewport, { width: 100, height: 30 })).toEqual({ left: 492, top: 284 });
  });

  it("anchors at the last visible line when the end of the selection is under the dock", () => {
    const visibleLine = makeRect(140, 280, 400, 302);
    const underDock = makeRect(140, 380, 300, 402);
    expect(quotePopoverPlacement(lines(visibleLine, underDock), viewport)).toEqual({ left: 304, top: 258 });
  });

  it("has no place when every selected line is under the header bar, under the dock, or outside the timeline", () => {
    expect(quotePopoverPlacement(lines(makeRect(140, 60, 300, 82)), viewport)).toBeNull();
    expect(quotePopoverPlacement(lines(makeRect(140, 372, 300, 394)), viewport)).toBeNull();
    expect(quotePopoverPlacement(lines(makeRect(140, -200, 300, -178), makeRect(140, 500, 300, 522)), viewport)).toBeNull();
  });
});

describe("QuoteSelection follows its selection", () => {
  // Client coordinates: the timeline box spans y 50..450; the header bar covers 50..86 and the
  // dock covers 370..450, so a line is in view while it overlaps y 86..370.
  function mount() {
    let activeRange: Range | null = null;
    const listeners = new Set<() => void>();
    const base = fakeBrowser();
    const browser = {
      ...base,
      selection: {
        read: () => activeRange,
        subscribe: (_root: Element, onChange: () => void) => {
          listeners.add(onChange);
          return () => {
            listeners.delete(onChange);
          };
        },
      },
    };
    const onQuote = vi.fn();
    let frame = makeRect(100, 50, 700, 450);
    let selectedLines = [makeRect(180, 200, 260, 222)];

    function Harness({ bottomInset }: { bottomInset: number }) {
      const scopeRef = useRef<HTMLDivElement>(null);
      return createElement(
        "div",
        { ref: scopeRef },
        createElement(
          "div",
          { "data-testid": "scroller" },
          createElement(
            "div",
            { className: "timeline-item", "data-item-id": "4.0" },
            createElement("div", { "data-quote-body": "" }, "hello exact\nselection"),
          ),
        ),
        createElement(QuoteSelection, { scope: scopeRef, items: [item], agentId: 12, onQuote, topInset: 36, bottomInset }),
      );
    }

    const view = renderWithBrowser(createElement(Harness, { bottomInset: 80 }), { browser });
    const root = view.container.firstElementChild!;
    root.getBoundingClientRect = () => frame;
    const textNode = view.container.querySelector("[data-quote-body]")!.firstChild!;
    const notify = () => act(() => listeners.forEach((onChange) => onChange()));
    return {
      onQuote,
      select() {
        const range = document.createRange();
        range.setStart(textNode, 0);
        range.setEnd(textNode, 5);
        range.getClientRects = () => makeRectList(selectedLines);
        range.getBoundingClientRect = () => selectedLines[0];
        document.getSelection()!.removeAllRanges();
        document.getSelection()!.addRange(range);
        activeRange = range;
        notify();
      },
      collapse() {
        document.getSelection()!.removeAllRanges();
        activeRange = null;
        notify();
      },
      // A scroll moves the selected lines on screen without any selectionchange; the scroll event
      // does not bubble, so it is fired on the inner scroller as the browser does.
      scrollTo(...rects: DOMRect[]) {
        selectedLines = rects;
        act(() => {
          screen.getByTestId("scroller").dispatchEvent(new Event("scroll"));
        });
      },
      resize(next: DOMRect) {
        frame = next;
        act(() => base.sizeWatches.filter((watch) => watch.target === root).forEach((watch) => watch.fire()));
      },
      setDock(bottomInset: number) {
        view.rerender(createElement(Harness, { bottomInset }));
      },
      popover: () => screen.queryByTestId("quote-selection-popover"),
    };
  }

  it("shows the Quote menu at the end of a fresh selection", () => {
    const view = mount();
    view.select();
    const popover = view.popover()!;
    expect(popover.hidden).toBe(false);
    expect([popover.style.left, popover.style.top]).toEqual(["164px", "178px"]);
  });

  it("moves with the selection while the timeline scrolls", () => {
    const view = mount();
    view.select();
    view.scrollTo(makeRect(180, 120, 260, 142));
    expect([view.popover()!.style.left, view.popover()!.style.top]).toEqual(["164px", "98px"]);
  });

  it("hides while the selection is out of view and keeps the selection", () => {
    const view = mount();
    view.select();
    view.scrollTo(makeRect(180, -40, 260, -18));
    expect(view.popover()!.hidden).toBe(true);
    view.scrollTo(makeRect(180, 380, 260, 402));
    expect(view.popover()!.hidden).toBe(true);
    view.scrollTo(makeRect(180, 60, 260, 82));
    expect(view.popover()!.hidden).toBe(true);
    expect(document.getSelection()!.rangeCount).toBe(1);
    expect(document.getSelection()!.toString()).toBe("hello");
  });

  it("reappears at the selection's new place once it scrolls back into view", () => {
    const view = mount();
    view.select();
    view.scrollTo(makeRect(180, 900, 260, 922));
    expect(view.popover()!.hidden).toBe(true);
    view.scrollTo(makeRect(300, 250, 420, 272));
    expect(view.popover()!.hidden).toBe(false);
    expect([view.popover()!.style.left, view.popover()!.style.top]).toEqual(["324px", "228px"]);
  });

  it("anchors a partly scrolled multi-line selection to its last visible line", () => {
    const view = mount();
    view.select();
    view.scrollTo(makeRect(140, 280, 400, 302), makeRect(140, 380, 300, 402));
    expect(view.popover()!.hidden).toBe(false);
    expect([view.popover()!.style.left, view.popover()!.style.top]).toEqual(["304px", "258px"]);
  });

  it("re-places on resize and when the dock rises over the selection", () => {
    const view = mount();
    view.select();
    view.resize(makeRect(0, 50, 600, 450));
    expect(view.popover()!.style.left).toBe("264px");
    view.setDock(260);
    expect(view.popover()!.hidden).toBe(true);
    view.setDock(80);
    expect(view.popover()!.hidden).toBe(false);
  });

  it("dismisses for good on Quote, Escape and a collapsed selection; scrolling does not revive it", () => {
    const view = mount();
    view.select();
    act(() => screen.getByRole("button", { name: "Quote selection" }).click());
    expect(view.onQuote).toHaveBeenCalledWith(expect.objectContaining({ text: "hello", source_item_id: "4.0" }));
    expect(view.popover()).toBeNull();
    view.scrollTo(makeRect(180, 210, 260, 232));
    expect(view.popover()).toBeNull();

    view.select();
    expect(view.popover()).not.toBeNull();
    act(() => {
      document.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape" }));
    });
    expect(view.popover()).toBeNull();
    view.scrollTo(makeRect(180, 220, 260, 242));
    expect(view.popover()).toBeNull();

    view.select();
    expect(view.popover()).not.toBeNull();
    view.collapse();
    expect(view.popover()).toBeNull();
  });
});

describe("live conversation UUID quotes", () => {
  const agentUuid = "0190a000-0000-7000-8000-000000000001";

  it("quotes public work replies, settled work items, inter-agent inputs, and imported history items", () => {
    const cases: readonly { item: BackendTimelineItem; role: "user" | "assistant" }[] = [
      {
        item: {
          ...item,
          item_id: `host-live:${agentUuid}:0:5:work:pub-1`,
          kind: "assistant_message",
          reply_mode: "naive",
          runtimeQuoteEligible: true,
        },
        role: "assistant",
      },
      {
        item: {
          ...item,
          item_id: `host-live:${agentUuid}:0:5:work:tool-1`,
          kind: "tool_call",
          runtimeQuoteEligible: true,
        },
        role: "assistant",
      },
      {
        item: {
          ...item,
          item_id: `host-live:${agentUuid}:0:5:work:out-1`,
          kind: "tool_call_output",
          runtimeQuoteEligible: true,
        },
        role: "assistant",
      },
      {
        item: {
          ...item,
          item_id: `host-live:${agentUuid}:0:5:work:reason-1`,
          kind: "reasoning",
          runtimeQuoteEligible: true,
        },
        role: "assistant",
      },
      {
        item: {
          ...item,
          item_id: `host-live:${agentUuid}:0:6:0`,
          kind: "user_message",
          source: "agent:405",
          runtimeQuoteEligible: true,
        },
        role: "user",
      },
      {
        item: {
          ...item,
          item_id: "4.0",
          kind: "assistant_message",
          runtimeQuoteEligible: undefined,
        },
        role: "assistant",
      },
    ];
    for (const { item: candidate, role } of cases) {
      const root = document.createElement("div");
      root.innerHTML = `<div class="timeline-item" data-item-id="${candidate.item_id}"><div data-quote-body>hello exact selection</div></div>`;
      const text = root.querySelector("[data-quote-body]")!.firstChild!;
      const range = document.createRange();
      range.setStart(text, 6);
      range.setEnd(text, 11);
      expect(quoteFromRange(range, root, [candidate], agentUuid)).toMatchObject({
        source_agent_id: agentUuid,
        source_item_id: candidate.item_id,
        source_role: role,
        text: "exact",
      });
    }
  });

  it("rejects unavailable markers and partial drafts in live conversations", () => {
    const { root, range } = fixture();
    expect(quoteFromRange(range, root, [{ ...item, kind: "system_note", runtimeQuoteEligible: false }], agentUuid)).toBeNull();
    expect(quoteFromRange(range, root, [{ ...item, partial: true, runtimeQuoteEligible: false }], agentUuid)).toBeNull();
  });

  it("uses clean sender identity without Message from prefix when quoting an inbound agent message", () => {
    const root = document.createElement("div");
    const inboundId = `host-live:${agentUuid}:0:7:0`;
    root.innerHTML = `<div class="timeline-item" data-item-id="${inboundId}"><div data-quote-body>hello exact selection</div></div>`;
    const text = root.querySelector("[data-quote-body]")!.firstChild!;
    const range = document.createRange();
    range.setStart(text, 6);
    range.setEnd(text, 11);
    const inboundItem: BackendTimelineItem = {
      ...item,
      item_id: inboundId,
      kind: "system_note",
      note_type: "peer_message",
      source: "agent:42?label=Claude+Duet&alias=17",
      runtimeQuoteEligible: true,
    };
    expect(quoteFromRange(range, root, [inboundItem], agentUuid)).toMatchObject({
      source_agent_id: agentUuid,
      source_item_id: inboundId,
      source_role: "user",
      author: "Claude Duet (#17)",
      text: "exact",
    });
  });
});
