// AgentRow tree-guide render tests — verify the 1px vertical line shows
// / hides correctly based on depth and ancestorsIsLast.

import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen } from "@testing-library/react";
import { beforeEach, afterEach, beforeAll, describe, expect, it, vi } from "vitest";

import {
  AGENT_HOVER_OPEN_DELAY_MS,
  AGENT_HOVER_WARMUP_MS,
  AgentHoverGroup,
  AgentRow,
} from "./agent-row";
import { fakeBrowser } from "@/lib/browser/testing";
import type { AgentRow as AgentRowType } from "@/lib/contracts/types";
import { capabilitiesForHarness } from "@/test-support/harness-capabilities";
import { renderWithBrowser as rtlRender } from "@/test-support/render";
import { WallClockProvider } from "@/lib/transport/transport-context";
import { resetTransport, transport } from "@/test-support/fake-api";
import { useStore } from "@/lib/state/store";
beforeEach(() => {
  resetTransport();
  transport.getSystemStatus.mockRejectedValue(new Error("no network in tests"));
  transport.getSettings.mockRejectedValue(new Error("no network in tests"));
  transport.putSetting.mockRejectedValue(new Error("no network in tests"));
  transport.getAgentInspectStatistics.mockResolvedValue({});
  transport.getAgentInspectLive.mockResolvedValue({});
});


afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.useRealTimers();
  transport.getAgentInspectStatistics.mockClear();
  transport.getAgentInspectLive.mockClear();
});

// meiva:note
// Radix ContextMenu calls pointer-capture / scroll APIs that happy-dom
// doesn't implement; stub them so the menu can open in the test DOM.
// meiva:link ui/web/src/docs/frontend-components/frontend-components.md
beforeAll(() => {
  Element.prototype.hasPointerCapture = () => false;
  Element.prototype.setPointerCapture = () => undefined;
  Element.prototype.releasePointerCapture = () => undefined;
  Element.prototype.scrollIntoView = () => undefined;
  Element.prototype.getAnimations = () => [];
});

// meiva:note
// AgentRow uses useQuery(["status"]) (machine badge) and useUserSettings
// (action confirmations) — wrap in QueryClientProvider so the hooks work. The fake
// transport REJECTS the settings reads: no real network in tests. On CI there is no
// gateway (fetches would spray ECONNREFUSED); locally a live gateway is
// worse — real prod settings would leak into the merged settings map and
// green-wash assertions that depend on the defaults. Tests that need
// non-default status / settings seed the query cache directly.
function render(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return rtlRender(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </WallClockProvider>,
  );
}

function renderWithSettings(ui: React.ReactElement, settings: Record<string, unknown>) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  qc.setQueryData(["user-settings"], settings);
  return rtlRender(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </WallClockProvider>,
  );
}

function ag(agent_id: number, overrides: Partial<AgentRowType> = {}): AgentRowType {
  const harness = overrides.harness ?? "meiva";
  return {
    agent_id,
    spawner: "user",
    harness,
    capabilities: capabilitiesForHarness(harness),
    fork_source_agent_id: null,
    status: "running",
    spawned_at: "2026-05-07T00:00:00.000000Z",
    last_active_at: "2026-05-07T00:00:00.000000Z", last_inbound_at: "2026-05-07T00:00:00.000000Z",
    label: null,
    machine: "test-machine",
    supports_vision: true,
    llm_model: null, reasoning_effort: null,
    liveness_state: "online",
    has_pending_question: false,
    has_unread_user_messages: false,
    ...overrides,
  };
}

const noop = () => undefined;
const baseProps = {
  label: undefined,
  active: false,
  pending: undefined,
  onSelect: noop,
  onRestart: noop,
  onFork: noop,
  onRename: noop,
  onCompact: noop,
};

function guides(container: HTMLElement) {
  return Array.from(container.querySelectorAll('[data-testid="tree-guide"]'));
}

describe("AgentRow tree-guide rendering", () => {
  it("shows a launch failure on the roster row even with status dots disabled", () => {
    render(<AgentRow {...baseProps} agent={ag(1, {
      status: "idling",
      availability: { reason: "launch_rejected", observed_at: new Date().toISOString() },
    })} depth={0} ancestorsIsLast={[]} />);
    expect(screen.getByText("Launch failed")).toBeTruthy();
  });

  it("does not show an ownership fallback when observation is missing", () => {
    render(<AgentRow {...baseProps} agent={ag(1)} depth={0} ancestorsIsLast={[]} />);
    expect(screen.queryByText("owner unknown")).toBeNull();
  });

  it("does not show stale observation details", () => {
    render(<AgentRow {...baseProps} agent={ag(1, { observation: {
      machine_probe_at: new Date(Date.now() - 180_000).toISOString(),
      machine_probe_valid_until: new Date(Date.now() - 60_000).toISOString(),
      runtime_owner: "unknown",
    } })} depth={0} ancestorsIsLast={[]} />);
    expect(screen.queryByText("probe stale")).toBeNull();
  });

  it("depth=0 (top-level): renders no guide bars", () => {
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(1)} depth={0} ancestorsIsLast={[]} />,
    );
    expect(guides(container)).toHaveLength(0);
  });

  it("depth=1 self not last: draws 1 bar at d=0", () => {
    // ancestorsIsLast = [parent.isLast, self.isLast].  parent may be
    // last or not — the line at d=0 is governed by self's position.
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(2)} depth={1} ancestorsIsLast={[false, false]} />,
    );
    const bars = guides(container);
    expect(bars).toHaveLength(1);
    expect(bars[0].getAttribute("data-depth")).toBe("0");
  });

  it("depth=1 parent is last but self is not: line still drawn (parent has children → line extends)", () => {
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(2)} depth={1} ancestorsIsLast={[true, false]} />,
    );
    const bars = guides(container);
    expect(bars).toHaveLength(1);
    expect(bars[0].getAttribute("data-depth")).toBe("0");
  });

  it("depth=1 self is last: bar still drawn (every child gets a line)", () => {
    // Every child at every depth gets a vertical bar — the lineage column
    // is contiguous; isLast does not suppress the bar.
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(3)} depth={1} ancestorsIsLast={[false, true]} />,
    );
    const bars = guides(container);
    expect(bars).toHaveLength(1);
    expect(bars[0].getAttribute("data-depth")).toBe("0");
  });

  it("depth=2 ancestorsIsLast=[false, false, true]: both d=0 and d=1 drawn (every child gets a line)", () => {
    // ancestorsIsLast = [grandparent.isLast, parent.isLast, self.isLast]
    // Every depth gets a bar — isLast does not suppress any line.
    const { container } = render(
      <AgentRow
        {...baseProps}
        agent={ag(4)}
        depth={2}
        ancestorsIsLast={[false, false, true]}
      />,
    );
    const bars = guides(container);
    expect(bars).toHaveLength(2);
    expect(bars[0].getAttribute("data-depth")).toBe("0");
    expect(bars[1].getAttribute("data-depth")).toBe("1");
  });

  it("depth=2 ancestorsIsLast=[true, false, false]: both d=0 and d=1 drawn (line extends through non-last children)", () => {
    // grandparent is last → but parent is not last, so the line at d=0
    // extends from grandparent down through this branch.  parent not last
    // and self not last → line at d=1 extends as well.
    const { container } = render(
      <AgentRow
        {...baseProps}
        agent={ag(5)}
        depth={2}
        ancestorsIsLast={[true, false, false]}
      />,
    );
    const bars = guides(container);
    expect(bars).toHaveLength(2);
    expect(bars[0].getAttribute("data-depth")).toBe("0");
    expect(bars[1].getAttribute("data-depth")).toBe("1");
  });
});

describe("AgentRow inline rename accessibility", () => {
  it("names the inline rename input", () => {
    render(
      <AgentRow
        {...baseProps}
        agent={ag(1)}
        label="Focus"
        depth={0}
        ancestorsIsLast={[]}
      />,
    );

    fireEvent.doubleClick(screen.getByText("#1 · Focus"));

    expect(screen.getByLabelText("Rename agent 1")).toBeTruthy();
  });
});

describe("AgentRow action button visibility", () => {
  // Task #723 (user ruling): the agent-switch row is a list item, not a
  // button — the global `button:not(:disabled) { cursor: pointer }` rule
  // (#709) must not give it a hand cursor. Class contract: cursor-default.
  it("agent switch row keeps the default cursor (no hand cursor)", () => {
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(1)} depth={0} ancestorsIsLast={[]} />,
    );
    const row = container.querySelector("li button");
    expect(row).not.toBeNull();
    expect(row!.className).toContain("cursor-default");
  });

  it("marks a hidden row and reports its Idle status", async () => {
    vi.useFakeTimers();
    render(
      <AgentRow {...baseProps} agent={ag(2, { status: "idling", display_to_user: false })} depth={0} ancestorsIsLast={[]} />,
    );
    const row = screen.getByText("#2").closest("button")!;
    expect(screen.getByRole("img", { name: "Hidden" })).toBeTruthy();
    expect(screen.getByText("#2").classList.contains("opacity-65")).toBe(true);

    fireEvent.mouseEnter(row);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));
    const card = screen.getByTestId("agent-hover-card");
    expect(card.textContent).toContain("Idle");
    expect(card.textContent).toContain("Hidden");
  });

  it.each([
    { visible: true, action: "Hide" },
    { visible: false, action: "Unhide" },
  ])("offers $action for its visibility", ({ visible, action }) => {
    const onVisibility = vi.fn();
    const { container } = render(
      <AgentRow
        {...baseProps}
        agent={ag(2, { status: "idling", display_to_user: visible })}
        depth={0}
        ancestorsIsLast={[]}
        onVisibility={onVisibility}
      />,
    );
    fireEvent.contextMenu(container.querySelector("li")!);
    expect(screen.getByRole("menuitem", { name: "Restart" })).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: "Compact" })).toBeTruthy();
    fireEvent.click(screen.getByRole("menuitem", { name: action }));
    expect(onVisibility).toHaveBeenCalledExactlyOnceWith(!visible);
  });
});

describe("AgentRow inspector reads", () => {
  it("hover and selection never start speculative inspector requests", async () => {
    vi.useFakeTimers();
    const onSelect = vi.fn();
    const { container } = render(
      <AgentRow {...baseProps} onSelect={onSelect} agent={ag(7)} depth={0} ancestorsIsLast={[]} />,
    );
    const row = container.querySelector("li > .agent-row-pill > button:first-child")!;
    fireEvent.mouseEnter(row);
    await act(() => vi.advanceTimersByTimeAsync(1_000));
    fireEvent.click(row);
    fireEvent.mouseLeave(row);
    expect(onSelect).toHaveBeenCalledOnce();
    expect(transport.getAgentInspectLive).not.toHaveBeenCalled();
    expect(transport.getAgentInspectStatistics).not.toHaveBeenCalled();
  });
});

describe("AgentRow machine badge (removed, task #3904)", () => {
  // The machine name left the tree — it renders in the Inspector's Liveness
  // block now. Multi-machine data must not print it.
  it("never renders the machine name", () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    qc.setQueryData(["status"], {
      cluster: { machines: [{ name: "m1" }, { name: "m2" }] },
    });
    const { queryByText } = rtlRender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <AgentRow {...baseProps} agent={ag(1)} depth={0} ancestorsIsLast={[]} />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    expect(queryByText("test-machine")).toBeNull();
  });
});

describe("AgentRow lifecycle markers", () => {
  function statusDot(container: HTMLElement): HTMLElement | null {
    return container.querySelector("li button > span.rounded-full");
  }

  it("an unread delivery does not stop the title shimmer or add a lifecycle dot", () => {
    const { container } = render(
      <AgentRow {...baseProps} agent={ag(1, { status: "running", has_unread_user_messages: true })} depth={0} ancestorsIsLast={[]} />,
    );
    const title = container.querySelector<HTMLElement>(".agent-title-working");
    expect(title?.textContent).toBe("#1");
    expect(statusDot(container)).toBeNull();
  });

  it("pins the working title shimmer to the shared clock at any tree depth", () => {
    const anim = { startTime: 1234 } as unknown as Animation;
    Element.prototype.getAnimations = () => [anim];
    try {
      const { container } = render(
        <AgentRow {...baseProps} agent={ag(2, { status: "running" })} depth={2} ancestorsIsLast={[false, true]} />,
      );
      const title = container.querySelector<HTMLElement>(".agent-title-working");
      expect(title).not.toBeNull();
      expect(anim.startTime).toBe(0);
    } finally {
      Element.prototype.getAnimations = () => [];
    }
  });

  it.each(["running", "idling"] as const)("omits the legacy %s dot with a legacy status setting", (status) => {
    const { container } = renderWithSettings(
      <AgentRow {...baseProps} agent={ag(1, { status })} depth={0} ancestorsIsLast={[]} />,
      { "display.show_agent_status": true },
    );
    expect(statusDot(container)).toBeNull();
  });

  it("offline: renders no grey dot and suppresses working title shimmer", () => {
    const { container } = render(
      <AgentRow
        {...baseProps}
        agent={ag(1, { status: "running", liveness_state: "offline" })}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    expect(statusDot(container)).toBeNull();
    expect(container.querySelector(".agent-title-working")).toBeNull();
  });

  it("mutes the title of a hidden row", () => {
    const { getByText } = render(<AgentRow {...baseProps} agent={ag(1, { display_to_user: false })} depth={0} ancestorsIsLast={[]} />);
    expect(getByText("#1").classList.contains("opacity-65")).toBe(true);
  });
});

// meiva:note
// Unified sidebar attention state: both a pending question and unread delivery light the
// inset orange bar without changing title weight or color.
// Open reply requests and question counts do not take part.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
describe("AgentRow attention indicator", () => {
  afterEach(() => useStore.setState({ readingAgentId: null }));
  function show(overrides: Partial<AgentRowType>) {
    return render(<AgentRow {...baseProps} agent={ag(1, overrides)} depth={0} ancestorsIsLast={[]} />);
  }

  it("shows no bar, no trailing placeholder slot, and normal title weight when quiet", () => {
    const { container } = render(
      <AgentRow
        {...baseProps}
        onInspect={noop}
        agent={ag(1, { active_schedules_count: 1 })}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    expect(screen.queryByRole("img")).toBeNull();
    expect(screen.queryByTestId("attention-bar")).toBeNull();
    expect(screen.queryByTestId("attention-slot")).toBeNull();
    const pill = container.querySelector(".agent-row-pill")!;
    expect(pill.classList.contains("pr-3")).toBe(true);
    expect(pill.classList.contains("relative")).toBe(false);
    const title = screen.getByText("#1");
    expect(title.classList.contains("text-foreground")).toBe(false);
    expect(title.classList.contains("font-medium")).toBe(false);
  });

  it("lights the unified right-edge orange bar without changing title weight or color when unread", () => {
    const { container } = show({ has_unread_user_messages: true });
    const bar = screen.getByRole("img", { name: "Unread update from the agent" });
    expect(bar).toBe(screen.getByTestId("attention-bar"));
    expect(bar.title).toBe("Unread update from the agent");
    expect(bar.parentElement).toBe(container.querySelector(".agent-row-pill"));
    expect(bar.className).toContain("pointer-events-none");
    expect(bar.className).toContain("absolute");
    expect(bar.className).toContain("right-[10px]");
    expect(bar.className).toContain("top-1/2");
    expect(bar.className).toContain("-translate-y-1/2");
    expect(bar.className).toContain("w-[2.5px]");
    expect(bar.className).toContain("h-3.5");
    expect(bar.className).toContain("bg-meiva-sunset-orange");
    expect(bar.className).not.toContain("ml-1.5");
    expect(bar.className).not.toContain("shrink-0");
    expect(container.querySelector(".agent-row-pill")!.classList.contains("pr-3")).toBe(true);
    expect(bar.querySelector("svg")).toBeNull();
    expect(bar.childElementCount).toBe(0);
    expect(container.querySelectorAll('[role="img"]')).toHaveLength(1);
    const title = screen.getByText("#1");
    expect(title.classList.contains("text-foreground")).toBe(false);
    expect(title.classList.contains("font-medium")).toBe(false);
  });

  it.each([true, false])("gives an offline runner the same bar and restores attention (unread=%s)", (unread) => {
    const agent = ag(1, { has_unread_user_messages: unread });
    const row = (liveness_state: AgentRowType["liveness_state"]) => (
      <AgentRow {...baseProps} agent={{ ...agent, liveness_state }} depth={0} ancestorsIsLast={[]} />
    );
    const { rerender } = render(row("online"));
    const slotClass = (element: HTMLElement) =>
      [...element.classList].filter((name) => !name.startsWith("bg-"));
    const barBefore = screen.queryByTestId("attention-bar");
    const positionBefore = barBefore ? slotClass(barBefore) : null;

    rerender(row("offline"));
    const errorBar = screen.getByTestId("attention-bar");
    expect(screen.getAllByRole("img")).toEqual([errorBar]);
    expect(errorBar.getAttribute("aria-label")).toBe("Offline — machine unreachable");
    expect(errorBar).toHaveProperty("title", "Offline — machine unreachable");
    expect(errorBar.className).toContain("bg-destructive");
    expect(errorBar.className).toContain("right-[10px]");
    expect(errorBar.className).not.toContain("bg-meiva-sunset-orange");
    if (positionBefore) expect(slotClass(errorBar)).toEqual(positionBefore);

    rerender(row("online"));
    if (unread) {
      const unreadBar = screen.getByRole("img", { name: "Unread update from the agent" });
      expect(slotClass(unreadBar)).toEqual(positionBefore);
      expect(unreadBar.className).toContain("bg-meiva-sunset-orange");
    } else {
      expect(screen.queryByTestId("attention-bar")).toBeNull();
    }
  });

  it("keeps the offline bar when an update becomes read and uses the new unread value after recovery", () => {
    const row = (liveness_state: AgentRowType["liveness_state"], has_unread_user_messages: boolean) => (
      <AgentRow {...baseProps} agent={ag(1, { liveness_state, has_unread_user_messages })} depth={0} ancestorsIsLast={[]} />
    );
    const { rerender } = render(row("offline", true));
    const marker = screen.getByRole("img", { name: "Offline — machine unreachable" }).className;

    act(() => useStore.setState({ readingAgentId: 1 }));
    rerender(row("offline", false));
    expect(screen.getByRole("img", { name: "Offline — machine unreachable" }).className).toBe(marker);

    act(() => useStore.setState({ readingAgentId: null }));
    rerender(row("online", false));
    expect(screen.queryByTestId("attention-bar")).toBeNull();
  });

  it("shows no bar when the runner is online and the agent has no question or unread delivery", () => {
    const { container } = show({});
    expect(container.querySelectorAll('[role="img"]')).toHaveLength(0);
    expect(screen.queryByTestId("attention-bar")).toBeNull();
  });

  it("uses the same unified right-edge orange bar without changing title styling when a question is pending", () => {
    const { container } = show({ has_pending_question: true, has_unread_user_messages: true });
    const bar = screen.getByRole("img", { name: "Question awaiting an answer" });
    expect(bar).toBe(screen.getByTestId("attention-bar"));
    expect(bar.title).toBe("Question awaiting an answer");
    expect(bar.className).toContain("w-[2.5px]");
    expect(bar.className).toContain("h-3.5");
    expect(bar.className).toContain("bg-meiva-sunset-orange");
    expect(bar.querySelector("svg")).toBeNull();
    expect(bar.childElementCount).toBe(0);
    expect(container.querySelectorAll('[role="img"]')).toHaveLength(1);
    const title = screen.getByText("#1");
    expect(title.classList.contains("text-foreground")).toBe(false);
    expect(title.classList.contains("font-medium")).toBe(false);
  });

  it("does not light for the conversation being read, but keeps a question lit", () => {
    useStore.setState({ readingAgentId: 1 });
    show({ has_unread_user_messages: true });
    expect(screen.queryByRole("img")).toBeNull();
    cleanup();
    show({ has_pending_question: true, has_unread_user_messages: true });
    expect(screen.getByRole("img", { name: "Question awaiting an answer" })).toBeTruthy();
  });

  it("lights an unread agent other than the one being read", () => {
    useStore.setState({ readingAgentId: 2 });
    show({ has_unread_user_messages: true });
    expect(screen.getByRole("img", { name: "Unread update from the agent" })).toBeTruthy();
  });

  it("keeps the pill non-positioned so TreeGuides stay visible on nested pending rows", () => {
    const { container } = render(
      <AgentRow
        {...baseProps}
        agent={ag(4, { has_unread_user_messages: true })}
        depth={2}
        ancestorsIsLast={[false, false, true]}
      />,
    );
    const pill = container.querySelector(".agent-row-pill")!;
    expect(pill.classList.contains("relative")).toBe(false);
    expect(guides(container)).toHaveLength(2);
    const bar = screen.getByTestId("attention-bar");
    expect(bar.parentElement).toBe(pill);
  });
});

describe("AgentRow hover card attention marks", () => {
  afterEach(() => useStore.setState({ readingAgentId: null }));
  async function openCard(overrides: Partial<AgentRowType>) {
    vi.useFakeTimers();
    const { container } = render(<AgentRow {...baseProps} agent={ag(1, overrides)} depth={0} ancestorsIsLast={[]} />);
    fireEvent.mouseEnter(container.querySelector("li > .agent-row-pill > button:first-child")!);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));
    return screen.getByTestId("agent-hover-card");
  }

  it("marks a pending question with the sidebar's orange question mark, with no count", async () => {
    const card = await openCard({ has_pending_question: true });
    expect(card.textContent).toContain("Question awaiting an answer");
    expect(card.textContent).not.toMatch(/awaiting reply|\d unread/);
    expect(card.querySelector("svg")?.getAttribute("class")).toContain("text-meiva-sunset-orange");
  });

  it("marks unread deliveries with the same orange dot as the row, with no count", async () => {
    const card = await openCard({ has_unread_user_messages: true });
    expect(card.textContent).toContain("Unread update from the agent");
    expect(card.textContent).not.toMatch(/\d+ unread/);
    expect(card.querySelector("p span.rounded-full.bg-meiva-sunset-orange")).not.toBeNull();
  });

  it("shows no attention line for a quiet agent, or for the conversation being read", async () => {
    const bare = await openCard({});
    expect(bare.textContent).not.toContain("awaiting");
    expect(bare.querySelector("p span.bg-meiva-sunset-orange")).toBeNull();
    cleanup();
    useStore.setState({ readingAgentId: 1 });
    const reading = await openCard({ has_unread_user_messages: true });
    expect(reading.textContent).not.toContain("Unread");
  });
});

describe("AgentRow single-line truncation and hover peek card", () => {
  it("truncates long labels on a single line instead of wrapping", () => {
    const longLabel = "investigate-distributed-postgres-connection-pool-saturation-on-worker-node";
    render(
      <AgentRow
        {...baseProps}
        agent={ag(180)}
        label={longLabel}
        depth={2}
        ancestorsIsLast={[false, true]}
      />,
    );
    const labelSpan = screen.getByText(`#180 · ${longLabel}`);
    expect(labelSpan.className).toContain("truncate");
    expect(labelSpan.className).toContain("min-w-0");
    expect(labelSpan.className).not.toContain("break-words");
  });

  it("opens the peek card after 400ms with full label, status, harness, machine, timing, and anomalies", async () => {
    vi.useFakeTimers();
    const nowMs = Date.parse("2026-05-07T03:00:00Z");
    const longLabel = "very-long-agent-label-that-gets-truncated-in-the-sidebar-tree";
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const { container } = rtlRender(
      <WallClockProvider wallNow={() => nowMs}>
        <QueryClientProvider client={qc}>
          <AgentRow
            {...baseProps}
            label={longLabel}
            agent={ag(180, {
              status: "running",
              harness: "claude_code",
              machine: "mac-studio",
              spawner: "agent:42",
              spawned_at: "2026-05-07T00:00:00Z",
              last_active_at: "2026-05-07T02:55:00Z",
            })}
            depth={0}
            ancestorsIsLast={[]}
          />
        </QueryClientProvider>
      </WallClockProvider>,
    );

    const row = container.querySelector("li > .agent-row-pill > button:first-child")!;
    fireEvent.mouseEnter(row);

    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS - 50));
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();

    await act(() => vi.advanceTimersByTimeAsync(50));
    const card = screen.getByTestId("agent-hover-card");
    expect(card.className).toContain("pointer-events-none");
    expect(card.textContent).toContain(`#180 · ${longLabel}`);
    expect(card.textContent).toContain("Working");
    expect(card.textContent).toContain("Claude Code");
    expect(card.textContent).toContain("mac-studio");
    expect(card.textContent).toContain("Active 5m ago");
    expect(card.textContent).not.toContain("Created 3h ago");
    expect(card.textContent).toContain("Created by #42");
    expect(card.textContent).not.toContain("awaiting reply");

    fireEvent.mouseLeave(row);
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();
  });

  it("shows Offline instead of Working in the hover peek card without a grey dot or duplicate line", async () => {
    vi.useFakeTimers();
    const { container } = render(
      <AgentRow
        {...baseProps}
        label="offline-agent"
        agent={ag(405, { status: "running", liveness_state: "offline" })}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );

    const row = container.querySelector("li > .agent-row-pill > button:first-child")!;
    fireEvent.mouseEnter(row);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));

    const card = screen.getByTestId("agent-hover-card");
    expect(card.textContent).toContain("Offline — machine unreachable");
    expect(card.textContent).not.toContain("Working");
    expect(card.querySelector(".bg-muted-foreground\\/50")).toBeNull();
    expect(
      card.textContent.split("Offline — machine unreachable").length,
    ).toBe(2);
  });

  // meiva:note
  // The peek card names the model and effort the agent's calls run with, each on its own row
  // (user 2026-11-08): a reader judging a row should not have to open the Inspector for the two
  // facts that decide how it behaves. A half the roster could not resolve renders nothing rather
  // than a placeholder — the card does not guess.
  it("names the resolved model and reasoning effort on their own rows", async () => {
    vi.useFakeTimers();
    const { container } = render(
      <AgentRow
        {...baseProps}
        label="model-row"
        agent={ag(181, { llm_model: "claude-fable-5-2[1m]", reasoning_effort: "xhigh" })}
        depth={0}
        ancestorsIsLast={[]}
      />,
    );
    fireEvent.mouseEnter(container.querySelector("li > .agent-row-pill > button:first-child")!);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));

    const model = screen.getByTestId("agent-hover-model");
    expect(model.textContent).toBe("ModelClaude Fable 5.2");
    const effort = screen.getByTestId("agent-hover-effort");
    expect(effort.textContent).toBe("EffortExtra High");
  });

  it("renders no model or effort row when the roster could not resolve them", async () => {
    vi.useFakeTimers();
    const { container } = render(
      <AgentRow {...baseProps} label="unknown-model" agent={ag(182)} depth={0} ancestorsIsLast={[]} />,
    );
    fireEvent.mouseEnter(container.querySelector("li > .agent-row-pill > button:first-child")!);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));

    expect(screen.getByTestId("agent-hover-card")).toBeTruthy();
    expect(screen.queryByTestId("agent-hover-model")).toBeNull();
    expect(screen.queryByTestId("agent-hover-effort")).toBeNull();
  });

  it("ignores brief pointer sweeps shorter than 400ms and switches in 0ms within the 300ms warm-up window", async () => {
    vi.useFakeTimers();
    const { container } = render(
      <AgentHoverGroup>
        <ul>
          <AgentRow {...baseProps} label="first-agent" agent={ag(10)} depth={0} ancestorsIsLast={[]} />
          <AgentRow {...baseProps} label="second-agent" agent={ag(20)} depth={0} ancestorsIsLast={[]} />
        </ul>
      </AgentHoverGroup>,
    );

    const buttons = container.querySelectorAll("li > .agent-row-pill > button:first-child");
    const first = buttons[0];
    const second = buttons[1];

    fireEvent.mouseEnter(first);
    await act(() => vi.advanceTimersByTimeAsync(150));
    fireEvent.mouseLeave(first);
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();

    fireEvent.mouseEnter(first);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));
    expect(screen.getByTestId("agent-hover-card").textContent).toContain("#10 · first-agent");

    fireEvent.mouseLeave(first);
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_WARMUP_MS - 100));
    fireEvent.mouseEnter(second);
    expect(screen.getByTestId("agent-hover-card").textContent).toContain("#20 · second-agent");

    fireEvent.mouseLeave(second);
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_WARMUP_MS + 10));

    fireEvent.mouseEnter(first);
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS));
    expect(screen.getByTestId("agent-hover-card").textContent).toContain("#10 · first-agent");
  });

  it("suppresses hover peek cards on coarse pointers so touch taps never stick a tooltip open", async () => {
    vi.useFakeTimers();
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const browser = fakeBrowser({ media: { "(pointer: coarse)": true } });
    const { container } = rtlRender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <AgentRow {...baseProps} label="touch-agent" agent={ag(30)} depth={0} ancestorsIsLast={[]} />
        </QueryClientProvider>
      </WallClockProvider>,
      { browser },
    );

    const row = container.querySelector("li > .agent-row-pill > button:first-child")!;
    fireEvent.mouseEnter(row);
    await act(() => vi.advanceTimersByTimeAsync(AGENT_HOVER_OPEN_DELAY_MS + 100));
    expect(screen.queryByTestId("agent-hover-card")).toBeNull();
  });
});


describe("AgentRow rename IME", () => {
  it.each([{ isComposing: true }, { isComposing: false, keyCode: 229 }])(
    "keeps editing during composition %j and commits on ordinary Enter",
    (ime) => {
      const onRename = vi.fn();
      render(<AgentRow {...baseProps} onRename={onRename} agent={ag(1)} label="Focus" depth={0} ancestorsIsLast={[]} />);
      fireEvent.doubleClick(screen.getByText("#1 · Focus"));
      const input = screen.getByLabelText("Rename agent 1");
      fireEvent.change(input, { target: { value: "New label" } });
      expect(fireEvent.keyDown(input, { key: "Enter", ...ime })).toBe(true);
      expect(onRename).not.toHaveBeenCalled();
      expect(screen.getByLabelText("Rename agent 1")).toBe(input);
      expect(fireEvent.keyDown(input, { key: "Enter" })).toBe(false);
      expect(onRename).toHaveBeenCalledOnce();
    },
  );
});


it.each(["blur", "Escape", "Shift+Enter"])("rename retains %s behavior", (action) => {
  const onRename = vi.fn();
  render(<AgentRow {...baseProps} onRename={onRename} agent={ag(1)} label="Focus" depth={0} ancestorsIsLast={[]} />);
  fireEvent.doubleClick(screen.getByText("#1 · Focus"));
  const input = screen.getByLabelText("Rename agent 1");
  fireEvent.change(input, { target: { value: "New label" } });
  if (action === "blur") fireEvent.blur(input);
  else fireEvent.keyDown(input, { key: action === "Escape" ? "Escape" : "Enter", shiftKey: true });
  expect(screen.queryByLabelText("Rename agent 1")).toBeNull();
  if (action === "Escape") expect(onRename).not.toHaveBeenCalled();
  else expect(onRename).toHaveBeenCalledWith("New label");
});

describe("AgentRow height stability", () => {
  it("locks Selection to the same desktop/touch height floor as RowActivity across quiet and busy rows", () => {
    const { container } = render(
      <ul>
        <AgentRow
          {...baseProps}
          onInspect={noop}
          agent={ag(10, {
            active_schedules_count: 0,
            active_shells_count: 0,
            active_workers_count: 0,
          })}
          label="quiet"
          depth={0}
          ancestorsIsLast={[]}
        />
        <AgentRow
          {...baseProps}
          onInspect={noop}
          pending="restarting"
          agent={ag(11, {
            display_to_user: false,
            liveness_state: "offline",
            has_pending_question: true,
            availability: { reason: "launch_rejected", observed_at: "2026-05-07T00:00:00.000000Z" },
            active_schedules_count: 2,
            active_shells_count: 1,
            active_workers_count: 3,
          })}
          label="busy"
          depth={0}
          ancestorsIsLast={[]}
        />
      </ul>,
    );

    const selections = Array.from(
      container.querySelectorAll("li > .agent-row-pill > button:first-child"),
    );
    expect(selections).toHaveLength(2);
    for (const selection of selections) {
      expect(selection.classList.contains("min-h-5")).toBe(true);
      expect(selection.classList.contains("pointer-coarse:min-h-6")).toBe(true);
    }

    const activityButtons = Array.from(
      container.querySelectorAll("li > .agent-row-pill > div button"),
    );
    expect(activityButtons).toHaveLength(3);
    for (const button of activityButtons) {
      expect(button.classList.contains("h-5")).toBe(true);
      expect(button.classList.contains("pointer-coarse:h-6")).toBe(true);
    }
    expect(activityButtons[0].querySelector("span > span")).toBeNull();
    expect(activityButtons[1].querySelector("span > span")?.classList.contains("absolute")).toBe(true);
    expect(activityButtons[2].querySelector("span > span")).toBeNull();
  });

  it("keeps the same height floor in rename editing state", () => {
    const { container } = render(
      <AgentRow {...baseProps} onInspect={noop} agent={ag(12)} label="rename-me" depth={0} ancestorsIsLast={[]} />,
    );
    fireEvent.doubleClick(screen.getByText("#12 · rename-me"));

    const selection = container.querySelector("li > .agent-row-pill > div:first-child")!;
    expect(selection.classList.contains("min-h-5")).toBe(true);
    expect(selection.classList.contains("pointer-coarse:min-h-6")).toBe(true);

    const input = screen.getByLabelText("Rename agent 12");
    expect(input.classList.contains("h-5")).toBe(true);
    expect(input.classList.contains("pointer-coarse:h-6")).toBe(true);
  });
});
