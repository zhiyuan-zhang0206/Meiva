import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";

import { TurnBlock } from "../run-block";
import { ServerClockOffset } from "../model/reasoning-clock";
import { summarizeTurn, type TurnSummary } from "../model/runs";
import { workSpan } from "../model/work-span";
import type { BackendTimelineItem } from "@/lib/contracts/types";

import { TimelineView } from "..";
import {
  cleanupTimelineTest, makeItem, renderTimeline, revealCollapsedCards,
} from "../view/timeline-test-mock";

afterEach(cleanup);

const SAMPLE_START = 1_700_000_000_000;

const sampleSummary: TurnSummary = {
  hasWork: true,
  sdkCalls: [{ method: "files.read", count: 2 }],
};

const sampleSpan = { startedAtMs: SAMPLE_START, endedAtMs: SAMPLE_START + 12_000 };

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

  it("skips re-rendering when a regroup rebuilds equal member ids and summary", () => {
    let renders = 0;
    const makeSummary = (): TurnSummary => {
      const sdkCalls = [{ method: "files.read", count: 2 }];
      const origMap = sdkCalls.map.bind(sdkCalls);
      sdkCalls.map = ((...args: Parameters<typeof origMap>) => {
        renders += 1;
        return origMap(...args);
      }) as typeof sdkCalls.map;
      return { ...sampleSummary, sdkCalls };
    };
    const onToggle = vi.fn();
    const block = (memberIds: string[], span: Partial<typeof sampleSpan> = {}) => (
      <TurnBlock id="turn-1" memberIds={memberIds} summary={makeSummary()} {...sampleSpan} {...span} expanded onToggle={onToggle} />
    );
    const { rerender } = render(block(["1.0", "1.1"]));
    expect(renders).toBe(1);

    rerender(block(["1.0", "1.1"]));
    expect(renders).toBe(1);

    rerender(block(["1.0", "1.1"], { endedAtMs: SAMPLE_START + 13_000 }));
    expect(renders).toBe(2);
    expect(screen.getByTestId("turn-toggle").textContent).toContain("Worked for 13s");

    rerender(block(["1.0", "1.1"], { startedAtMs: SAMPLE_START + 1_000, endedAtMs: SAMPLE_START + 13_000 }));
    expect(renders).toBe(3);
  });

  it("ticks the live clock only while its turn is active", () => {
    vi.useFakeTimers();
    try {
      vi.setSystemTime(SAMPLE_START + 14_000);
      const { rerender } = render(
        <TurnBlock id="turn-1" memberIds={["1.0"]} summary={sampleSummary} {...sampleSpan} expanded={false} turnActive onToggle={vi.fn()} />,
      );
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 14s");
      act(() => { vi.advanceTimersByTime(1_000); });
      expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 15s");
      expect(vi.getTimerCount()).toBe(1);

      rerender(
        <TurnBlock id="turn-1" memberIds={["1.0"]} summary={sampleSummary} {...sampleSpan} expanded={false} turnActive={false} onToggle={vi.fn()} />,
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
          <TurnBlock id={id} memberIds={[]} summary={sampleSummary} {...sampleSpan} expanded={false}
            turnActive onToggle={vi.fn()} />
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

  it("scopes clicks to the narrow title button rather than the full sticky header bar or SDK chips", () => {
    const onToggle = vi.fn();
    render(
      <TurnBlock id="turn-8" memberIds={["8.0"]} summary={sampleSummary} expanded={true} onToggle={onToggle} />,
    );
    const button = screen.getByTestId("turn-toggle");
    const header = button.closest<HTMLElement>("[data-turn-header]")!;
    fireEvent.click(header);
    fireEvent.click(screen.getByText("files.read"));
    expect(onToggle).not.toHaveBeenCalled();

    fireEvent.click(button);
    expect(onToggle).toHaveBeenCalledTimes(1);
    expect(onToggle).toHaveBeenCalledWith("turn-8", true, button);
  });
});

const spanOf = (work: readonly BackendTimelineItem[]) => {
  const { startMs, endMs } = workSpan({ above: [], work, before: null, answer: null });
  return { startedAtMs: startMs, endedAtMs: endMs };
};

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
      blockItem("reasoning", "h10.0", { started_at: iso(0), ended_at: iso(4 * MIN) }),
      blockItem("tool_call", "h20.0", { started_at: iso(4 * MIN), ended_at: iso(5 * MIN) }),
      blockItem("tool_call_output", "h30.0", { started_at: iso(5 * MIN), ended_at: iso(10 * MIN) }),
    ];

    const seg2Live = [
      ...seg1,
      blockItem("user_message", "h40.0", { source: "agent:211", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      blockItem("tool_call", "h50.0", { started_at: iso(70 * MIN), ended_at: null }),
    ];

    vi.setSystemTime(t0 + 73 * MIN);
    const { unmount } = render(
      <TurnBlock
        id="h10.0"
        memberIds={seg2Live.map((it) => it.item_id)}
        summary={summarizeTurn(seg2Live)}
        {...spanOf(seg2Live)}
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
        {...spanOf(seg2Live)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={true}
      />,
    );
    expect(screen.getByText("Working for 73m 5s")).toBeTruthy();

    const settled = [
      ...seg1,
      blockItem("user_message", "h40.0", { source: "agent:211", started_at: iso(70 * MIN), ended_at: iso(70 * MIN) }),
      blockItem("tool_call", "h50.0", { started_at: iso(70 * MIN), ended_at: iso(71 * MIN) }),
      blockItem("tool_call_output", "h60.0", { started_at: iso(71 * MIN), ended_at: iso(80 * MIN) }),
    ];
    cleanup();
    render(
      <TurnBlock
        id="h10.0"
        memberIds={settled.map((it) => it.item_id)}
        summary={summarizeTurn(settled)}
        {...spanOf(settled)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={false}
      />,
    );
    expect(screen.getByText("Worked for 80m")).toBeTruthy();
  });

  it("counts smoothly from the wait through the first step and settles without jumping", () => {
    vi.useFakeTimers();
    const startMs = Date.parse("2026-12-04T05:00:00.000Z");
    const iso = (offsetMs: number) => new Date(startMs + offsetMs).toISOString();
    vi.setSystemTime(startMs + 5_000);

    const { rerender } = render(
      <TurnBlock id="1.0" memberIds={[]} summary={summarizeTurn([])} hasDetails={false} expanded={false}
        onToggle={vi.fn()} turnActive startedAtMs={startMs} />,
    );
    expect(screen.getByText("Working for 5s")).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText("Working for 7s")).toBeTruthy();

    const inFlightItems = [
      blockItem("reasoning", "1.0", {
        started_at: iso(0),
        ended_at: null,
      }),
    ];
    rerender(
      <TurnBlock
        id="1.0"
        memberIds={["1.0"]}
        summary={summarizeTurn(inFlightItems)}
        {...spanOf(inFlightItems)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={true}
      />,
    );
    expect(screen.getByText("Working for 7s")).toBeTruthy();

    act(() => {
      vi.advanceTimersByTime(2_000);
    });
    expect(screen.getByText("Working for 9s")).toBeTruthy();

    const settledItems = [
      blockItem("reasoning", "1.0", {
        started_at: iso(0),
        ended_at: iso(9_000),
      }),
    ];
    rerender(
      <TurnBlock
        id="1.0"
        memberIds={["1.0"]}
        summary={summarizeTurn(settledItems)}
        {...spanOf(settledItems)}
        expanded={false}
        onToggle={vi.fn()}
        turnActive={false}
      />,
    );
    expect(screen.getByText("Worked for 9s")).toBeTruthy();
  });
});

describe("TurnBlock worked details", () => {
  afterEach(cleanupTimelineTest);

  it("shows the duration and SDK chips above the expanded work", () => {
    renderTimeline(<TimelineView items={[
      makeItem({
        item_id: "1.0",
        kind: "reasoning",
        payload: "I will check the project notes.",
        started_at: "2026-12-04T05:00:00Z",
        ended_at: "2026-12-04T05:00:02Z",
      }),
      makeItem({
        item_id: "2.0",
        kind: "tool_call",
        payload: "meiva.files.read('notes.md')",
        sdk_calls: [{ method: "files.read", count: 2 }],
        started_at: "2026-12-04T05:00:02Z",
        ended_at: "2026-12-04T05:00:09Z",
      }),
      makeItem({
        item_id: "3.0",
        kind: "tool_call_output",
        payload: "Notes loaded.",
        started_at: "2026-12-04T05:00:09Z",
        ended_at: "2026-12-04T05:00:12Z",
      }),
    ]} />);

    const toggle = screen.getByRole("button", { name: "Worked for 12s" });
    expect(toggle.closest("[data-turn-header]")?.textContent).toBe("Worked for 12s");
    revealCollapsedCards();

    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    const header = toggle.closest("[data-turn-header]");
    const rows = Array.from(header?.children ?? [], (row) => row.textContent);
    expect(rows).toEqual(["Worked for 12s", "files.read × 2"]);
    expect(screen.getByText("I will check the project notes.")).toBeTruthy();
    expect(screen.getByTestId("python-code").textContent).toBe("meiva.files.read('notes.md')");
    expect(screen.getByText("Notes loaded.")).toBeTruthy();
  });
});
