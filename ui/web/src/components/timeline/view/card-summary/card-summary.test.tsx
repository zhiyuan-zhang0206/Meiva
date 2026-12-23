import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render } from "@/lib/transport/tests/wall-clock-render";
import { afterEach, describe, expect, it, vi } from "vitest";

import type { BackendTimelineItem } from "@/lib/contracts/types";

import { CardHeader, messageCardConfig } from "../../card";
import { LiveClockGate, ServerClockOffset } from "../../model/reasoning-clock";

afterEach(() => {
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
