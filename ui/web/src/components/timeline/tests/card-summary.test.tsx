import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { screen, within } from "@testing-library/react";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { TimelineView } from "..";
import { CardHeader, messageCardConfig } from "../card";
import { LiveClockGate, ServerClockOffset } from "../model/reasoning-clock";
import { cleanupTimelineTest, makeItem, renderTimeline, revealCollapsedCards } from "../view/timeline-test-mock";

afterEach(() => {
  cleanupTimelineTest();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const T0 = "2026-12-04T05:00:00.000Z";
const T0_MS = Date.parse(T0);

function item(
  kind: BackendTimelineItem["kind"],
  overrides: Partial<BackendTimelineItem> = {},
): BackendTimelineItem {
  return {
    item_id: "0.0",
    kind,
    source: null,
    payload: "",
    created_at: T0,
    inbound_id: null,
    show_timestamp: true,
    ...overrides,
  };
}

const noop = vi.fn();

function renderWithQuery(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

describe("CardHeader rich summaries", () => {

  it("reasoning with partial=true and started_at renders live 'Thinking for' shifted by ServerClockOffset", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 1_000);
    const rItem = item("reasoning", {
      payload: "t",
      partial: true,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <ServerClockOffset.Provider value={2_000}>
        <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />
      </ServerClockOffset.Provider>,
    );
    expect(container.textContent).toContain("Thinking for 3s");
  });

  it("completed reasoning missing ended_at does not tick", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 5_000);
    const rItem = item("reasoning", {
      item_id: "done-no-end",
      payload: "t",
      partial: false,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(rItem)!;
    const { container } = renderWithQuery(
      <CardHeader item={rItem} config={cfg} expanded={false} onToggle={noop} />,
    );
    expect(container.textContent).toBe("Thinking");
    expect(container.textContent).not.toContain("Thinking for");
  });

  it("committed 0ms duration → all three inner blocks show a floored timer", () => {
    const cases: [BackendTimelineItem["kind"], string][] = [
      ["reasoning", "Thought for 0.1s"],
      ["tool_call", "Wrote tool call for 0.1s"],
      ["tool_call_output", "Ran in 0.1s"],
    ];
    for (const [kind, expected] of cases) {
      const it = item(kind, { payload: "x", started_at: T0, ended_at: T0 });
      const cfg = messageCardConfig(it)!;
      const { container } = renderWithQuery(
        <CardHeader item={it} config={cfg} expanded={false} onToggle={noop} />,
      );
      expect(container.textContent).toContain(expected);
    }
  });

  it("code_output live execution (partial=true, started_at set) shows 'Running for' and freezes when LiveClockGate closes", () => {
    vi.useFakeTimers();
    vi.setSystemTime(T0_MS + 2_000);
    const oItem = item("tool_call_output", {
      payload: "running...",
      partial: true,
      started_at: T0,
      ended_at: null,
    });
    const cfg = messageCardConfig(oItem)!;
    const { container, rerender } = renderWithQuery(
      <LiveClockGate value>
        <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />
      </LiveClockGate>,
    );
    expect(container.textContent).toContain("Running for 2s");

    rerender(
      <LiveClockGate value={false}>
        <CardHeader item={oItem} config={cfg} expanded={false} onToggle={noop} />
      </LiveClockGate>,
    );
    expect(container.textContent).toBe("Output");
  });
});

describe("the tool named by an output's header", () => {
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(T0_MS + 3_000);
  });

  function call(id: string, tool: Partial<BackendTimelineItem>): BackendTimelineItem {
    return makeItem({ item_id: `call-${id}`, kind: "tool_call", payload: `input ${id}`, ...tool });
  }

  function output(id: string, overrides: Partial<BackendTimelineItem> = {}): BackendTimelineItem {
    return makeItem({
      item_id: `output-${id}`,
      parent_item_id: `call-${id}`,
      kind: "tool_call_output",
      payload: `result ${id}`,
      started_at: T0,
      ended_at: new Date(T0_MS + 2_000).toISOString(),
      ...overrides,
    });
  }

  const running = { partial: true, status: "streaming", ended_at: null } as const;
  const external = (name: string) => ({ source: name, tool_name: name });

  function view(items: BackendTimelineItem[], turnActive = false) {
    return <TimelineView items={items} threadKey="1" turnActive={turnActive} />;
  }

  function header(itemId: string): string {
    const row = document.querySelector<HTMLElement>(`.timeline-item[data-item-id="${itemId}"]`);
    if (!row) throw new Error(`no row ${itemId}`);
    return within(row).getByTestId("card-toggle").textContent;
  }

  const outputs = () => ["output-1", "output-2", "output-3"].map(header);

  it("names the tool of each parallel output while it runs and after it returns", () => {
    const calls = [call("1", external("Bash")), call("2", external("Read")), call("3", external("search_web"))];
    const { rerender } = renderTimeline(view([...calls, output("1", running), output("2"), output("3", running)], true));
    revealCollapsedCards();
    expect(outputs()).toEqual(["Running for 3s · Bash", "Ran in 2s · Read", "Running for 3s · search_web"]);

    rerender(view([...calls, output("1"), output("2"), output("3", { started_at: null, ended_at: null })]));
    expect(outputs()).toEqual(["Ran in 2s · Bash", "Ran in 2s · Read", "Output · search_web"]);
  });

  it("names an execute_code output by the SDK calls of its block, or execute_code when there are none", () => {
    renderTimeline(view([
      call("1", { sdk_calls: [{ method: "files.read", count: 3 }, { method: "agents.spawn", count: 1 }] }),
      call("2", { sdk_calls: null }),
      call("3", { source: "execute_code", sdk_calls: [{ method: "shell.run", count: 2 }] }),
      output("1"),
      output("2"),
      output("3"),
    ]));
    revealCollapsedCards();
    expect(outputs()).toEqual([
      "Ran in 2s · agents.spawn × 1 · files.read × 3",
      "Ran in 2s · execute_code",
      "Ran in 2s · shell.run × 2",
    ]);
  });

  it("shows the status alone for an output without a loaded call, and names it once the older page lands", () => {
    const rows = [
      output("1"),
      output("2", { parent_item_id: null }),
      output("3", { started_at: null, ended_at: null }),
    ];
    const { rerender } = renderTimeline(view(rows));
    revealCollapsedCards();
    expect(outputs()).toEqual(["Ran in 2s", "Ran in 2s", "Output"]);

    rerender(view([call("1", external("Bash")), call("3", external("Grep")), ...rows]));
    expect(outputs()).toEqual(["Ran in 2s · Bash", "Ran in 2s", "Output · Grep"]);
  });

  it("finds the call above a reply that splits the work into two blocks", () => {
    renderTimeline(view([
      call("1", external("Bash")),
      makeItem({ item_id: "reply", kind: "assistant_message", payload: "Still working", reply_mode: "naive" }),
      output("1"),
    ]));
    expect(screen.getAllByTestId("turn-toggle")).toHaveLength(2);
    revealCollapsedCards();
    expect(header("output-1")).toBe("Ran in 2s · Bash");
  });
});
