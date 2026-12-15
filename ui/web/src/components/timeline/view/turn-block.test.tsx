import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";

import { PendingLiveActivityWindow, TurnBlock } from "../run-block";
import { ServerClockOffset } from "../model/reasoning-clock";
import { summarizeTurn, type TurnSummary } from "../model/runs";
import type { BackendTimelineItem } from "@/lib/contracts/types";

afterEach(cleanup);

const SAMPLE_START = 1_700_000_000_000;

const sampleSummary: TurnSummary = {
  total: 3,
  thinking: 1,
  code: 1,
  output: 1,
  turns: 1,
  systemPrompts: 0,
  compactSummaries: 0,
  memories: 0,
  agentMessages: 0,
  systemNotes: 0,
  startedAtMs: SAMPLE_START,
  endedAtMs: SAMPLE_START + 12_000,
  sdkCalls: [{ method: "files.read", count: 2 }],
};

describe("TurnBlock component", () => {
  it("renders aggregate SDK chips in namespace and count order once expanded", () => {
    const summary = {
      ...sampleSummary,
      sdkCalls: [
        { method: "agents.spawn", count: 1 },
        { method: "files.read", count: 3 },
        { method: "files.write", count: 2 },
        { method: "shell.run", count: 10 },
      ],
    };
    render(
      <TurnBlock id="turn-1" memberIds={["1.0", "1.1"]} summary={summary} expanded={false} onToggle={vi.fn()}>
        <div>detail rows</div>
      </TurnBlock>,
    );
    const collapsedHeader = screen.getByTestId("turn-toggle").closest("[data-turn-header]")!;
    expect(collapsedHeader.querySelectorAll('span[class="text-foreground/80"]').length).toBe(0);

    render(
      <TurnBlock id="turn-1" memberIds={["1.0", "1.1"]} summary={summary} expanded onToggle={vi.fn()}>
        <div>detail rows</div>
      </TurnBlock>,
    );
    const toggles = screen.getAllByTestId("turn-toggle");
    const expandedToggle = toggles[toggles.length - 1];
    const expandedHeader = expandedToggle.closest("[data-turn-header]")!;
    expect(expandedToggle.querySelectorAll('span[class="text-foreground/80"]').length).toBe(0);
    const methods = Array.from(expandedHeader
      .querySelectorAll('span[class="text-foreground/80"]'))
      .map((chip) => chip.textContent);
    expect(methods).toEqual(["agents.spawn", "files.read", "files.write", "shell.run"]);
  });

  it("renders collapsed turn block without sticky classes or inner scrollport", () => {
    const { container } = render(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0", "1.1"]}
        summary={sampleSummary}
        expanded={false}
        onToggle={vi.fn()}
      >
        <div data-testid="detail-content">detail rows</div>
      </TurnBlock>,
    );

    const toggle = screen.getByTestId("turn-toggle");
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    expect(toggle.getAttribute("data-expanded")).toBe("false");
    expect(toggle.classList).toContain("w-fit");
    expect(toggle.classList).toContain("max-w-full");
    expect(toggle.classList).toContain("cursor-pointer");
    expect(toggle.className).not.toContain("w-[calc(100%+0.5rem)]");
    expect(toggle.className).not.toContain("sticky");
    expect(header.getAttribute("data-expanded")).toBe("false");
    expect(header.className).not.toContain("sticky");
    expect(header.classList).toContain("pt-0.5");
    expect(header.classList).toContain("pb-0.5");
    expect(header.classList).toContain("rounded-md");
    expect(header.classList).toContain("gap-0.5");
    expect(header.className).toContain("w-[calc(100%+0.5rem)]");
    expect(container.querySelector('[data-turn-scroll="true"]')).toBeNull();
  });

  it("renders an expanded turn with a sticky header and a natural-height body", () => {
    const { container } = render(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0", "1.1"]}
        summary={sampleSummary}
        expanded={true}
        onToggle={vi.fn()}
      >
        <div data-testid="detail-content">detail rows</div>
      </TurnBlock>,
    );

    const root = container.firstElementChild!;
    expect(root.className).not.toContain("rounded-xl");
    expect(root.className).not.toContain("border");
    expect(root.classList).toContain("isolate");

    const toggle = screen.getByTestId("turn-toggle");
    const header = toggle.closest<HTMLElement>("[data-turn-header]")!;
    expect(toggle.getAttribute("data-expanded")).toBe("true");
    expect(toggle.classList).toContain("w-fit");
    expect(toggle.classList).toContain("max-w-full");
    expect(toggle.classList).toContain("cursor-pointer");
    expect(toggle.classList).not.toContain("sticky");
    expect(toggle.className).not.toContain("w-[calc(100%+0.5rem)]");
    expect(header.getAttribute("data-expanded")).toBe("true");
    expect(header.classList).toContain("sticky");
    expect(header.classList).toContain("top-[52px]");
    expect(header.classList).toContain("pt-0.5");
    expect(header.classList).toContain("pb-2.5");
    expect(header.classList).not.toContain("py-2.5");
    expect(header.classList).toContain("before:-top-2");
    expect(header.classList).toContain("before:h-2");
    expect(header.classList).toContain("before:bg-background");
    expect(header.classList).toContain("before:pointer-events-none");
    expect(header.classList).toContain("rounded-none");
    expect(header.classList).toContain("gap-1");
    expect(header.classList).toContain("bg-background");
    expect(header.className).toContain("w-[calc(100%+0.5rem)]");

    // meiva:note
    // No inner scrollport and no height cap: the body is part of the timeline's
    // own flow, so the block is exactly as tall as its content (user ruling
    // 2026-11-09).
    // meiva:link ui/web/src/docs/frontend-components/timeline-view/deep-collapse.md
    expect(screen.queryByTestId("turn-scroll-viewport")).toBeNull();
    const rail = screen.getByTestId("detail-content").parentElement;
    expect(rail?.classList).toContain("mt-1");
    expect(rail?.className).toContain("ml-1.5");
    expect(rail?.className).toContain("pl-2");
    expect(rail?.className).not.toContain("pl-3");
    expect(rail?.className).not.toContain("border");
  });

  it("keeps identical top padding across collapsed and expanded states so toggling never shifts the title row", () => {
    const { rerender } = render(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0", "1.1"]}
        summary={sampleSummary}
        expanded={false}
        onToggle={vi.fn()}
      >
        <div>detail rows</div>
      </TurnBlock>,
    );
    const collapsedToggle = screen.getByTestId("turn-toggle");
    const collapsedHeader = collapsedToggle.closest<HTMLElement>("[data-turn-header]")!;
    const topClasses = (el: HTMLElement) =>
      Array.from(el.classList).filter((cls) => /^(pt-|py-|-?mt-|-?my-)/.test(cls));
    expect(topClasses(collapsedHeader)).toEqual(["pt-0.5"]);
    expect(topClasses(collapsedToggle)).toEqual([]);

    rerender(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0", "1.1"]}
        summary={sampleSummary}
        expanded={true}
        onToggle={vi.fn()}
      >
        <div>detail rows</div>
      </TurnBlock>,
    );
    const expandedToggle = screen.getByTestId("turn-toggle");
    const expandedHeader = expandedToggle.closest<HTMLElement>("[data-turn-header]")!;
    expect(topClasses(expandedHeader)).toEqual(["pt-0.5"]);
    expect(topClasses(expandedToggle)).toEqual([]);
  });

  it("shares the identical unboxed chrome when liveWindow is true", () => {
    const { container } = render(
      <TurnBlock
        id="turn-live"
        memberIds={["1.0"]}
        summary={sampleSummary}
        expanded={true}
        turnActive={true}
        liveWindow={true}
        onToggle={vi.fn()}
      >
        <div>live row</div>
      </TurnBlock>,
    );

    const root = container.firstElementChild!;
    expect(root.getAttribute("data-live-activity-window")).toBe("true");
    expect(root.className).not.toContain("rounded-xl");
    expect(screen.queryByTestId("activity-scroll-viewport")).toBeNull();
    expect(screen.getByText("live row")).toBeTruthy();
  });

  it("renders PendingLiveActivityWindow as an inline unboxed Working header row without a spinner", () => {
    render(<PendingLiveActivityWindow startedAtMs={Date.now()} />);
    const pending = screen.getByTestId("pending-live-activity-window");
    expect(pending.getAttribute("data-live-activity-window")).toBe("true");
    expect(pending.getAttribute("role")).toBe("status");
    expect(pending.className).not.toContain("rounded-xl");
    expect(pending.textContent).toBe("Working for 1s");
    expect(pending.querySelector("svg")).toBeTruthy();
    expect(pending.querySelector(".animate-spin")).toBeNull();
    expect(pending.querySelector("button")).toBeNull();
  });

  it("skips re-rendering when a regroup rebuilds equal member ids and summary", () => {
    let renders = 0;
    const makeSummary = (over: Partial<TurnSummary> = {}): TurnSummary => {
      const sdkCalls = [{ method: "files.read", count: 2 }];
      const origMap = sdkCalls.map.bind(sdkCalls);
      sdkCalls.map = ((...args: Parameters<typeof origMap>) => {
        renders += 1;
        return origMap(...args);
      }) as typeof sdkCalls.map;
      return { ...sampleSummary, ...over, sdkCalls };
    };
    const onToggle = vi.fn();
    const block = (memberIds: string[], summary: TurnSummary) => (
      <TurnBlock id="turn-1" memberIds={memberIds} summary={summary} expanded onToggle={onToggle} />
    );
    const { rerender } = render(block(["1.0", "1.1"], makeSummary()));
    expect(renders).toBe(1);

    rerender(block(["1.0", "1.1"], makeSummary()));
    expect(renders).toBe(1);

    rerender(block(["1.0", "1.1"], makeSummary({ endedAtMs: SAMPLE_START + 13_000 })));
    expect(renders).toBe(2);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 13s");

    rerender(block(["1.0", "1.1"], makeSummary({ startedAtMs: SAMPLE_START + 1_000, endedAtMs: SAMPLE_START + 13_000 })));
    expect(renders).toBe(3);
  });

  it("ticks the live clock only while its turn is active", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 14_000);
      const live = { ...sampleSummary, startedAtMs: SAMPLE_START, endedAtMs: SAMPLE_START + 12_000 };
      const { rerender } = render(
        <TurnBlock id="turn-1" memberIds={["1.0"]} summary={live} expanded={false} turnActive onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 14s");
      act(() => { vi.advanceTimersByTime(1_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 15s");
      expect(vi.getTimerCount()).toBe(1);

      rerender(
        <TurnBlock id="turn-1" memberIds={["1.0"]} summary={live} expanded={false} turnActive={false} onToggle={vi.fn()} />,
      );
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("holds whole seconds across a backward clock correction during the same turn", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 5_000);
      const renderBlock = (offset: number, id: string) => (
        <ServerClockOffset.Provider value={offset}>
          <TurnBlock id={id} memberIds={[]} summary={sampleSummary} expanded={false}
            turnActive ownerTurn onToggle={vi.fn()} />
        </ServerClockOffset.Provider>
      );
      const { rerender } = render(renderBlock(0, "turn-1"));
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 5s");
      rerender(renderBlock(-1_500, "turn-1"));
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 5s");
      act(() => { vi.advanceTimersByTime(2_500); });
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 6s");
      rerender(renderBlock(-5_500, "turn-2"));
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Working for 2s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps ticking between blocks from the block's first item started_at", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 64_000);
      const betweenBlocks: TurnSummary = {
        ...sampleSummary,
        startedAtMs: SAMPLE_START,
        endedAtMs: SAMPLE_START + 62_000,
      };
      render(
        <TurnBlock id="turn-gap" memberIds={["1.0"]} summary={betweenBlocks} expanded={false} turnActive onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1m 4s");
      act(() => { vi.advanceTimersByTime(3_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1m 7s");
      act(() => { vi.advanceTimersByTime(10_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1m 17s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("stops the live clock on settle and reports the block's settled duration", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 64_000);
      const settledSummary: TurnSummary = {
        ...sampleSummary,
        startedAtMs: SAMPLE_START,
        endedAtMs: SAMPLE_START + 64_000,
      };
      const { rerender } = render(
        <TurnBlock id="turn-settle" memberIds={["1.0"]} summary={settledSummary} expanded={false} turnActive onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1m 4s");
      rerender(
        <TurnBlock id="turn-settle" memberIds={["1.0"]} summary={settledSummary} expanded={false} onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 1m 4s");
      expect(vi.getTimerCount()).toBe(0);
    } finally {
      vi.useRealTimers();
    }
  });

  it("ticks smoothly for an external harness active turn with server timestamps", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 4_000);
      const harnessLive: TurnSummary = {
        ...sampleSummary,
        startedAtMs: SAMPLE_START,
        endedAtMs: null,
      };
      render(
        <TurnBlock id="turn-harness" memberIds={["1.0"]} summary={harnessLive} expanded={false} turnActive onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 4s");
      act(() => { vi.advanceTimersByTime(2_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 6s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("keeps 'Working for 1s' steady on activeTurnStartedAt without showing 0s", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(100_000);
      const noteOnly: TurnSummary = {
        ...sampleSummary,
        total: 1,
        thinking: 0,
        code: 0,
        output: 0,
        turns: 0,
        systemNotes: 1,
        startedAtMs: null,
        endedAtMs: null,
        sdkCalls: [],
      };
      render(
        <TurnBlock id="turn-note" memberIds={["1.0"]} summary={noteOnly} expanded={false} turnActive activeTurnStartedAtMs={100_000} onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 1s");
      expect(screen.getByTestId("turn-toggle").textContent).not.toContain("0s");

      act(() => { vi.advanceTimersByTime(2_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 2s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("calls onToggle with its id and current state", () => {
    const onToggle = vi.fn();
    render(
      <TurnBlock id="turn-7" memberIds={["7.0"]} summary={sampleSummary} expanded={false} onToggle={onToggle} />,
    );
    const button = screen.getByTestId("turn-toggle");
    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalledWith("turn-7", false, button);
  });

  it("scopes clicks to the narrow title button rather than the full sticky header bar, summary, or SDK chips", () => {
    const onToggle = vi.fn();
    render(
      <TurnBlock id="turn-8" memberIds={["8.0"]} summary={sampleSummary} expanded={true} onToggle={onToggle} />,
    );
    const button = screen.getByTestId("turn-toggle");
    const header = button.closest<HTMLElement>("[data-turn-header]")!;
    fireEvent.click(header);
    fireEvent.click(screen.getByText(/1 turn/));
    fireEvent.click(screen.getByText("files.read"));
    expect(onToggle).not.toHaveBeenCalled();

    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(onToggle).toHaveBeenCalledWith("turn-8", true, button);
  });

  it("locks the collapse wrapper shrinkable on the inline axis without blocking sticky descendants (#3305)", () => {
    const { container, rerender } = render(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0"]}
        summary={sampleSummary}
        expanded={true}
        onToggle={vi.fn()}
      >
        <div>detail rows</div>
      </TurnBlock>,
    );
    const grid = container.querySelector('[class*="grid-rows-"]');
    const clip = grid?.firstElementChild;
    expect(grid).not.toBeNull();
    expect(clip?.className).toContain("overflow-x-clip");
    expect(clip?.className).not.toContain("overflow-hidden");
    expect(clip?.className).toContain("min-w-0");

    rerender(
      <TurnBlock
        id="turn-1"
        memberIds={["1.0"]}
        summary={sampleSummary}
        expanded={false}
        onToggle={vi.fn()}
      >
        <div>detail rows</div>
      </TurnBlock>,
    );
    expect(clip?.className).toContain("overflow-hidden");
    expect(clip?.className).toContain("min-w-0");
  });

  it("measures the pinned turn header height into --turn-header-height and updates on resize", () => {
    let headerHeight = 54;
    let roCallback: ResizeObserverCallback | null = null;
    vi.stubGlobal(
      "ResizeObserver",
      class {
        constructor(cb: ResizeObserverCallback) {
          roCallback = cb;
        }
        observe = vi.fn();
        disconnect = vi.fn();
      },
    );
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(function (this: HTMLElement) {
      if (this.hasAttribute("data-turn-header")) {
        return DOMRect.fromRect({ width: 320, height: headerHeight });
      }
      return DOMRect.fromRect();
    });

    try {
      const { container, rerender } = render(
        <TurnBlock
          id="turn-height"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={true}
          onToggle={vi.fn()}
        >
          <div>detail rows</div>
        </TurnBlock>,
      );
      const root = container.firstElementChild as HTMLElement;
      expect(root.style.getPropertyValue("--turn-header-height")).toBe("54px");

      headerHeight = 72;
      act(() => {
        roCallback?.(
          [{ borderBoxSize: [{ blockSize: 72, inlineSize: 320 }] } as unknown as ResizeObserverEntry],
          {} as ResizeObserver,
        );
      });
      expect(root.style.getPropertyValue("--turn-header-height")).toBe("72px");

      rerender(
        <TurnBlock
          id="turn-height"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={false}
          onToggle={vi.fn()}
        >
          <div>detail rows</div>
        </TurnBlock>,
      );
      expect(root.style.getPropertyValue("--turn-header-height")).toBe("");
    } finally {
      vi.unstubAllGlobals();
      vi.restoreAllMocks();
    }
  });

  it("does not crash when ResizeObserver is unavailable", () => {
    vi.stubGlobal("ResizeObserver", undefined);
    try {
      const { container } = render(
        <TurnBlock
          id="turn-no-ro"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={true}
          onToggle={vi.fn()}
        >
          <div>detail rows</div>
        </TurnBlock>,
      );
      const root = container.firstElementChild as HTMLElement;
      expect(root.style.getPropertyValue("--turn-header-height")).toBe("0px");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

function blockItem(
  kind: BackendTimelineItem["kind"],
  id: string,
  extra: Partial<BackendTimelineItem> = {},
): BackendTimelineItem {
  return {
    item_id: id,
    kind,
    source: null,
    payload: "",
    created_at: null,
    inbound_id: null,
    show_timestamp: true,
    ...extra,
  };
}

describe("Work block definition-A duration semantics (spec section 6)", () => {
  afterEach(() => {
    cleanup();
    vi.useRealTimers();
  });

  it("keeps the exact same Working / Worked reading across unmount+remount (reload/switch) and multi-turn blocks", () => {
    vi.useFakeTimers();
    const t0 = Date.parse("2026-12-04T05:00:00.000Z");
    const MIN = 60_000;
    const iso = (offsetMs: number) => new Date(t0 + offsetMs).toISOString();

    const seg1 = [
      blockItem("agent_reasoning", "h10.0", { started_at: iso(0), ended_at: iso(4 * MIN) }),
      blockItem("agent_code", "h20.0", { started_at: iso(4 * MIN), ended_at: iso(5 * MIN) }),
      blockItem("code_output", "h30.0", { started_at: iso(5 * MIN), ended_at: iso(10 * MIN) }),
    ];

    const seg2Live = [
      ...seg1,
      blockItem("inbound_chat", "h40.0", { source: "agent:228", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      blockItem("agent_code", "h50.0", { started_at: iso(70 * MIN), ended_at: null }),
    ];

    vi.setSystemTime(t0 + 73 * MIN);
    const { unmount } = render(
      <TurnBlock
        id="h10.0"
        memberIds={seg2Live.map((it) => it.item_id)}
        summary={summarizeTurn(seg2Live)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={true}
      />,
    );
    expect(screen.getByText("Working for 73m")).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(5_000);
    });
    expect(screen.getByText("Working for 73m 5s")).toBeTruthy();

    unmount();
    render(
      <TurnBlock
        id="h10.0"
        memberIds={seg2Live.map((it) => it.item_id)}
        summary={summarizeTurn(seg2Live)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={true}
      />,
    );
    expect(screen.getByText("Working for 73m 5s")).toBeTruthy();

    const settled = [
      ...seg1,
      blockItem("inbound_chat", "h40.0", { source: "agent:228", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      blockItem("agent_code", "h50.0", { started_at: iso(70 * MIN), ended_at: iso(71 * MIN) }),
      blockItem("code_output", "h60.0", { started_at: iso(71 * MIN), ended_at: iso(80 * MIN) }),
    ];
    cleanup();
    render(
      <TurnBlock
        id="h10.0"
        memberIds={settled.map((it) => it.item_id)}
        summary={summarizeTurn(settled)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={false}
      />,
    );
    expect(screen.getByText("Worked for 80m")).toBeTruthy();
  });

  it("shows plain Worked with no warning icon when block timestamps are missing", () => {
    const legacy = [blockItem("agent_code", "h0.0"), blockItem("code_output", "h1.0")];
    const summary = summarizeTurn(legacy);
    expect(summary.startedAtMs).toBeNull();
    expect(summary.endedAtMs).toBeNull();

    render(
      <TurnBlock
        id="h0.0"
        memberIds={["h0.0", "h1.0"]}
        summary={summary}
        expanded={false}
        onToggle={vi.fn()}
      />,
    );
    expect(screen.getByText("Worked")).toBeTruthy();
    expect(screen.queryByRole("img")).toBeNull();
  });

  it("counts smoothly from PendingLiveActivityWindow through TurnBlock and settles without jumping", () => {
    vi.useFakeTimers();
    const startMs = Date.parse("2026-12-04T05:00:00.000Z");
    const iso = (offsetMs: number) => new Date(startMs + offsetMs).toISOString();
    vi.setSystemTime(startMs + 5_000);

    const { rerender } = render(<PendingLiveActivityWindow startedAtMs={startMs} />);
    expect(screen.getByText("Working for 5s")).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText("Working for 7s")).toBeTruthy();

    const inFlightItems = [
      blockItem("agent_reasoning", "1.0", {
        started_at: iso(0),
        ended_at: null,
      }),
    ];
    rerender(
      <TurnBlock
        id="1.0"
        memberIds={["1.0"]}
        summary={summarizeTurn(inFlightItems)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={true}
        activeTurnStartedAtMs={startMs}
      />,
    );
    expect(screen.getByText("Working for 7s")).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText("Working for 9s")).toBeTruthy();

    const settledItems = [
      blockItem("agent_reasoning", "1.0", {
        started_at: iso(0),
        ended_at: iso(9_000),
      }),
    ];
    rerender(
      <TurnBlock
        id="1.0"
        memberIds={["1.0"]}
        summary={summarizeTurn(settledItems)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={false}
      />,
    );
    expect(screen.getByText("Worked for 9s")).toBeTruthy();
  });
});

describe("Working title Silver Glint shimmer", () => {
  afterEach(cleanup);

  it("applies timeline-title-working only to the active TurnBlock title span, never to icons, chevron, or summary", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 5_000);
      const { container, rerender } = render(
        <TurnBlock
          id="turn-shimmer"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={true}
          turnActive={true}
          onToggle={vi.fn()}
        >
          <div>detail</div>
        </TurnBlock>,
      );

      const toggle = screen.getByTestId("turn-toggle");
      const shimmerEl = toggle.querySelector(".timeline-title-working");
      expect(shimmerEl).not.toBeNull();
      expect(shimmerEl?.tagName).toBe("SPAN");
      expect(shimmerEl?.textContent).toContain("Working for");
      expect(toggle.querySelectorAll(".timeline-title-working")).toHaveLength(1);
      for (const svg of container.querySelectorAll("svg")) {
        expect(svg.classList.contains("timeline-title-working")).toBe(false);
      }

      rerender(
        <TurnBlock
          id="turn-shimmer"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={true}
          turnActive={false}
          onToggle={vi.fn()}
        >
          <div>detail</div>
        </TurnBlock>,
      );
      expect(toggle.querySelector(".timeline-title-working")).toBeNull();
      expect(toggle.textContent).toContain("Worked for");
    } finally {
      vi.useRealTimers();
    }
  });

  it("omits timeline-title-working on settled TurnBlocks (Worked for / Context)", () => {
    const activityOnly: TurnSummary = {
      ...sampleSummary,
      thinking: 0,
      code: 0,
      output: 0,
      startedAtMs: null,
      endedAtMs: null,
    };
    const { container } = render(
      <TurnBlock
        id="turn-settled"
        memberIds={["1.0"]}
        summary={activityOnly}
        expanded={false}
        onToggle={vi.fn()}
      />,
    );
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Context");
    expect(container.querySelector(".timeline-title-working")).toBeNull();
  });

  it("applies timeline-title-working to PendingLiveActivityWindow title span only and formats whole seconds", () => {
    vi.useFakeTimers();
    try {
      const startMs = 1_700_000_000_000;
      vi.setSystemTime(startMs + 450);

      const { rerender } = render(<PendingLiveActivityWindow startedAtMs={null} />);
      const pending = screen.getByTestId("pending-live-activity-window");
      const shimmerEl = pending.querySelector(".timeline-title-working");
      expect(shimmerEl).not.toBeNull();
      expect(shimmerEl?.tagName).toBe("SPAN");
      expect(shimmerEl?.textContent).toBe("Working");
      expect(pending.querySelectorAll(".timeline-title-working")).toHaveLength(1);
      expect(pending.querySelector("svg")?.classList.contains("timeline-title-working")).toBe(false);

      rerender(<PendingLiveActivityWindow startedAtMs={startMs} />);
      const timedEl = pending.querySelector(".timeline-title-working");
      expect(timedEl?.textContent).toBe("Working for 1s");
      expect(timedEl?.textContent).not.toContain("0s");
      expect(timedEl?.textContent).not.toContain(".");

      act(() => {
        vi.advanceTimersByTime(500);
      });
      expect(pending.querySelector(".timeline-title-working")?.textContent).toBe("Working for 1s");

      act(() => {
        vi.advanceTimersByTime(1_500);
      });
      expect(pending.querySelector(".timeline-title-working")?.textContent).toBe("Working for 2s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("displays sub-1s durations as 1s on TurnBlock headers for both active and settled states", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 850);
      const subSecondSummary: TurnSummary = {
        ...sampleSummary,
        startedAtMs: SAMPLE_START,
        endedAtMs: SAMPLE_START + 850,
      };
      const { rerender } = render(
        <TurnBlock
          id="turn-subsec"
          memberIds={["s1"]}
          summary={subSecondSummary}
          expanded={false}
          turnActive
          onToggle={vi.fn()}
        />,
      );
      expect(screen.getByTestId("turn-toggle").querySelector(".timeline-title-working")?.textContent).toBe("Working for 1s");

      rerender(
        <TurnBlock
          id="turn-subsec"
          memberIds={["s1"]}
          summary={subSecondSummary}
          expanded={false}
          turnActive={false}
          onToggle={vi.fn()}
        />,
      );
      expect(screen.getByTestId("turn-toggle").querySelector(".timeline-title-working")).toBeNull();
      expect(screen.getByTestId("turn-toggle").textContent).toBe("Worked for 1s");
      expect(screen.getByTestId("turn-toggle").textContent).not.toContain("0s");
      expect(screen.getByTestId("turn-toggle").textContent).not.toContain("0.9s");

      rerender(
        <TurnBlock
          id="turn-subsec"
          memberIds={["s1"]}
          summary={{ ...subSecondSummary, endedAtMs: SAMPLE_START + 1_900 }}
          expanded={false}
          turnActive={false}
          onToggle={vi.fn()}
        />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 1s");
    } finally {
      vi.useRealTimers();
    }
  });

  it("pins active shimmer animation startTime to 0 in both TurnBlock and PendingLiveActivityWindow", () => {
    const prevDescriptor = Object.getOwnPropertyDescriptor(Element.prototype, "getAnimations");
    const activeTurnAnim = { startTime: 2345 } as unknown as Animation;
    const inactiveTurnAnim = { startTime: 6789 } as unknown as Animation;
    const pendingAnim = { startTime: 4567 } as unknown as Animation;
    let currentAnim = inactiveTurnAnim;
    Element.prototype.getAnimations = () => [currentAnim];

    try {
      const { rerender } = render(
        <TurnBlock
          id="turn-sync"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={false}
          turnActive={false}
          onToggle={vi.fn()}
        />,
      );
      expect(inactiveTurnAnim.startTime).toBe(6789);

      currentAnim = activeTurnAnim;
      rerender(
        <TurnBlock
          id="turn-sync"
          memberIds={["1.0"]}
          summary={sampleSummary}
          expanded={false}
          turnActive={true}
          onToggle={vi.fn()}
        />,
      );
      expect(activeTurnAnim.startTime).toBe(0);

      currentAnim = pendingAnim;
      render(<PendingLiveActivityWindow startedAtMs={SAMPLE_START} />);
      expect(pendingAnim.startTime).toBe(0);
    } finally {
      if (prevDescriptor) {
        Object.defineProperty(Element.prototype, "getAnimations", prevDescriptor);
      } else {
        delete (Element.prototype as { getAnimations?: unknown }).getAnimations;
      }
    }
  });
});
