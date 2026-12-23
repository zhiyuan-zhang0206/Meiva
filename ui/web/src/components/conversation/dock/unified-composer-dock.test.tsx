import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { preloadChatMarkdown } from "@/components/content/markdown";
import { ScrollArea } from "@/components/ui/scroll-area";
import type { DockDescendant } from "@/lib/agents/live-tree";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  LiveShell,
  PendingChatMessage,
  PendingQuestion,
  Quote,
  StepItem,
} from "@/lib/contracts/types";
import { QUESTION_REGION_MAX_HEIGHT_CLASS } from "@/lib/layout/layout";
import { useStore } from "@/lib/state/store";
import { renderWithProviders } from "@/test-support/render";

import { userPending } from "./dock-panels";
import { UnifiedComposerDock, type UnifiedComposerDockProps } from "./unified-composer-dock";

const WALL_NOW = Date.parse("2026-12-21T12:00:00Z");
const AGENT_A = "0190a000-0000-7000-8000-00000045a111" as AgentUuid;
const AGENT_B = "0190a000-0000-7000-8000-00000045a222" as AgentUuid;
const CHILD_AGENT = "0190a000-0000-7000-8000-00000045a333" as AgentUuid;

beforeAll(preloadChatMarkdown);
beforeEach(() => {
  useStore.setState({ questionDrafts: {}, questionPanelCollapsed: {} });
});
afterEach(cleanup);

function makeStep(index: number, status: StepItem["status"] = "pending", title = `Step ${index}`): StepItem {
  return { title, status, status_changed_at: "2026-12-21T11:00:00Z" };
}

function makeSteps(over: Partial<AgentStepsSnapshot> = {}): AgentStepsSnapshot {
  return {
    goal: "Inspect the change and verify every detail across a very long multi-line objective statement",
    steps: [
      makeStep(1, "done", "Read docs"),
      makeStep(2, "in_progress", "Implement dock"),
      makeStep(3, "skipped", "Old check"),
      makeStep(4, "pending", "Run vitest"),
      makeStep(5, "pending", "Open PR"),
    ],
    updated_at: "2026-12-21T11:05:00Z",
    max_visible_items: 6,
    ...over,
  };
}

function makeQuestion(id: number): PendingQuestion {
  return {
    id,
    title: `Question ${id}`,
    content: null,
    created_at: new Date(2026, 11, 21, 10, id * 5).toISOString(),
    question: { type: "text", note_suggestion: `Suggestion ${id}` },
  };
}

function makeShell(id: number, label = `npm run watch --filter pkg-${id}`): LiveShell {
  return {
    task_id: `shell:${id}`,
    kind: "shell",
    source: "platform",
    status: "running",
    label,
    started_at: new Date(WALL_NOW - 125_000).toISOString(),
    inspectable: true,
    shell_session_id: id,
  };
}

function makeDescendant(over: Partial<DockDescendant> = {}): DockDescendant {
  return {
    key: CHILD_AGENT,
    agent: CHILD_AGENT,
    alias: "99",
    label: "Background worker session",
    working: true,
    liveness: "working",
    node: "mini",
    harness: "claude_code",
    ...over,
  };
}

function makePending(over: Partial<PendingChatMessage> & { id: number }): PendingChatMessage {
  return {
    source: "user",
    sender: "user",
    content: "hello",
    images: null,
    ...over,
  };
}

function makeQuote(over: Partial<Quote> = {}): Quote {
  return {
    source_agent_id: 7,
    source_item_id: "item-1",
    author: "Agent 7",
    text: "a selected passage",
    ...over,
  };
}

function renderDock(overrides: Partial<UnifiedComposerDockProps> = {}) {
  const props: UnifiedComposerDockProps = {
    agentId: AGENT_A,
    maxWidthCss: "768px",
    answerQuestions: () => Promise.resolve({ kind: "settled" as const }),
    onQuestionsSettled: () => undefined,
    onQuestionsChanged: () => undefined,
    ...overrides,
  };
  return renderWithProviders(<UnifiedComposerDock {...props} />, { wallNow: () => WALL_NOW });
}

describe("userPending", () => {
  it("keeps user-originated rows and upload batches while dropping agent/automation/system rows", () => {
    const queued = userPending([
      makePending({ id: 1 }),
      makePending({
        id: 2,
        source: "system:upload",
        sender: "system",
        files: [{ name: "report.pdf", size: 1024, content_type: "application/pdf", url: "/uploads/0" }],
      }),
      makePending({ id: 3, source: "agent:3", sender: "agent" }),
      makePending({ id: 4, source: "schedule:7", sender: "automation" }),
      makePending({ id: 5, source: "system", sender: "system" }),
    ]);
    expect(queued.map((p) => p.id)).toEqual([1, 2]);
  });
});

describe("UnifiedComposerDock", () => {
  it("renders nothing when all four sources are empty", () => {
    renderDock({
      questions: [],
      steps: { goal: null, steps: [], updated_at: null, max_visible_items: 6 },
      shells: [],
      descendants: [],
      pendingMessages: [],
    });
    expect(screen.queryByTestId("composer-dock")).toBeNull();
  });

  it("renders all 4 tabs in exact order with static monochrome icons and no spinners or emphasis colors", () => {
    renderDock({
      questions: [makeQuestion(1), makeQuestion(2)],
      steps: makeSteps(),
      shells: [makeShell(1), makeShell(2)],
      descendants: [makeDescendant(), makeDescendant({ key: "ext:1", agent: undefined, alias: null, label: "Ext session" })],
      pendingMessages: [makePending({ id: 1, content: "follow up" })],
    });

    const dock = screen.getByTestId("composer-dock");
    expect(Array.from(dock.classList)).toEqual(expect.arrayContaining(["relative", "z-30"]));
    expect(dock.style.maxWidth).toBe("768px");

    const tabs = within(dock).getAllByRole("tab");
    expect(tabs.map((el) => el.dataset.testid)).toEqual([
      "dock-tab-questions",
      "dock-tab-steps",
      "dock-tab-running",
      "dock-tab-pending",
    ]);

    // Strictly static monochrome bar and tabs: no spinning rings, no pulses, no warning/accent colors.
    const tablist = within(dock).getByRole("tablist");
    expect(tablist.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);
    expect(tablist.innerHTML).not.toMatch(/animate-(spin|pulse)|amber|emerald|green|yellow|orange|blue|red|destructive/);
    const toggle = screen.getByTestId("composer-dock-toggle");
    expect(toggle.className).not.toMatch(/animate-|amber|emerald|green|yellow|orange|blue|red|destructive/);

    // Steps tab keeps the word "Steps" and progress count in both expanded and collapsed states.
    expect(screen.getByTestId("dock-tab-steps").textContent).toBe("Steps1/5");
    fireEvent.click(toggle);
    expect(dock.getAttribute("data-composer-dock")).toBe("closed");
    expect(screen.getByTestId("dock-tab-steps").textContent).toBe("Steps1/5");

    // Running tab shows separate counts for shells and descendants.
    const runningTab = screen.getByTestId("dock-tab-running");
    expect(runningTab.getAttribute("aria-label")).toBe("2 running shells, 2 active descendants");
    expect(runningTab.textContent).toContain("2");
    expect(runningTab.textContent).toContain("·");

    // Pending sits last.
    expect(tabs.at(-1)?.dataset.testid).toBe("dock-tab-pending");
  });

  it("hides Questions and Pending tabs when each count is zero", () => {
    renderDock({
      questions: [],
      steps: makeSteps(),
      shells: [makeShell(1)],
      descendants: [],
      pendingMessages: [makePending({ id: 1, source: "system", sender: "system", content: "ignored" })],
    });
    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    expect(screen.queryByTestId("dock-tab-pending")).toBeNull();
    expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();
    expect(screen.getByTestId("dock-tab-running")).toBeTruthy();
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
  });

  it("shows Steps multi-line objective with no Goal prefix, no truncate, tight padding, and a single working ring", async () => {
    const goal = "Inspect the change and verify every detail across a very long multi-line objective statement";
    renderDock({
      steps: makeSteps({
        goal,
        steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1, i === 6 ? "in_progress" : "done")),
      }),
    });

    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    const goalEl = screen.getByTestId("agent-steps-goal");
    expect(goalEl.textContent).toBe(goal);
    expect(goalEl.textContent).not.toMatch(/^Goal\b/i);
    expect(goalEl.className).toContain("whitespace-normal");
    expect(goalEl.className).toContain("break-words");
    expect(goalEl.className).not.toContain("truncate");
    expect(goalEl.className).toContain("px-3");
    expect(goalEl.className).toContain("py-1.5");

    const list = screen.getByTestId("agent-steps-list");
    expect(list.getAttribute("data-scrollable")).toBe("true");
    expect(list.querySelectorAll("[data-testid=working-ring]")).toHaveLength(1);
    expect(list.querySelectorAll("[title]")).toHaveLength(0);

    const viewport = screen.getByTestId("agent-steps-viewport");
    const area = viewport.closest<HTMLElement>('[data-slot="scroll-area"]');
    expect(area?.style.getPropertyValue("--agent-steps-max-height")).toBe("12rem");

    vi.useFakeTimers();
    try {
      const track = area?.querySelector('[data-slot="scroll-area-scrollbar"]');
      expect(track?.getAttribute("data-visible")).toBe("false");
      fireEvent.scroll(viewport);
      expect(track?.getAttribute("data-visible")).toBe("true");
      await act(() => vi.advanceTimersByTimeAsync(800));
      expect(track?.getAttribute("data-visible")).toBe("false");
    } finally {
      vi.useRealTimers();
    }
  });

  it.each([
    ["pending", "lucide-circle", "text-foreground/80"],
    ["paused", "lucide-circle-pause", "text-foreground"],
    ["done", "lucide-circle-check", "text-muted-foreground"],
    ["skipped", "lucide-circle-minus", "line-through"],
  ] as const)("draws a %s step with %s", (status, icon, titleClass) => {
    renderDock({ steps: makeSteps({ steps: [makeStep(1, status)] }) });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    const row = screen.getByTestId("agent-steps-list").querySelector(`[data-step-status="${status}"]`);
    const drawn = [...(row?.querySelector("svg")?.classList ?? [])].filter((name) => name.startsWith("lucide-"));
    expect(drawn).toContain(icon);
    expect(drawn.includes("lucide-circle-pause")).toBe(status === "paused");
    expect(row?.querySelector("[data-testid=working-ring]")).toBeNull();
    const title = screen.getByText("Step 1");
    expect(title.classList.contains(titleClass)).toBe(true);
    expect(title.classList.contains("font-medium")).toBe(false);
  });

  it("draws an in-progress step with the working ring and a bold title", () => {
    renderDock({ steps: makeSteps() });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    const row = screen.getByTestId("agent-steps-list").querySelector('[data-step-status="in_progress"]');
    expect(row?.querySelector("[data-testid=working-ring]")?.classList.contains("text-muted-foreground")).toBe(true);
    expect(row?.querySelector("svg")).toBeNull();
    expect(screen.getByText("Implement dock").classList.contains("font-medium")).toBe(true);
  });

  it.each([
    { name: "the in-progress step", statuses: { 3: "paused", 7: "in_progress" }, shown: "Step 8" },
    { name: "the paused step when none is in progress", statuses: { 7: "paused" }, shown: "Step 8" },
  ] as const)("scrolls a long list to $name", ({ statuses, shown }) => {
    const scrolled: (string | null)[] = [];
    const original = Object.getOwnPropertyDescriptor(Element.prototype, "scrollIntoView");
    Object.defineProperty(Element.prototype, "scrollIntoView", {
      configurable: true,
      value(this: Element) { scrolled.push(this.textContent); },
    });
    try {
      const byIndex: Partial<Record<number, StepItem["status"]>> = statuses;
      renderDock({ steps: makeSteps({ steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1, byIndex[i])) }) });
      fireEvent.click(screen.getByTestId("dock-tab-steps"));
      expect(scrolled).toEqual([shown]);
    } finally {
      if (original) Object.defineProperty(Element.prototype, "scrollIntoView", original);
      else Reflect.deleteProperty(Element.prototype, "scrollIntoView");
    }
  });

  it("counts only done steps in the tab", () => {
    renderDock({ steps: makeSteps({ steps: [makeStep(1, "done"), makeStep(2, "paused"), makeStep(3, "skipped")] }) });
    expect(screen.getByTestId("dock-tab-steps").textContent).toBe("Steps1/3");
  });

  it("draws step icons from step status alone, whatever is running", () => {
    const icons = () => [...screen.getByTestId("agent-steps-list").querySelectorAll("[data-step-status]")]
      .map((row) => [row.getAttribute("data-step-status"), row.firstElementChild?.outerHTML]);
    renderDock({ steps: makeSteps() });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    const idle = icons();
    expect(screen.getAllByTestId("working-ring")).toHaveLength(1);
    cleanup();
    renderDock({ steps: makeSteps(), shells: [makeShell(1)], descendants: [makeDescendant()] });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    expect(icons()).toEqual(idle);
  });

  it("scrolls Steps inside the shared ScrollArea without native overflow classes", () => {
    render(
      <>
        <ScrollArea data-testid="reference" viewportClassName="max-h-24"><div style={{ height: 500 }} /></ScrollArea>
        <UnifiedComposerDock
          agentId={AGENT_A}
          steps={makeSteps({ steps: Array.from({ length: 8 }, (_, i) => makeStep(i + 1)) })}
        />
      </>,
    );
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    const stepsArea = screen.getByTestId("agent-steps-viewport").closest<HTMLElement>('[data-slot="scroll-area"]')!;
    const reference = screen.getByTestId("reference");
    expect(stepsArea.querySelector('[data-slot="scroll-area-scrollbar"]')!.className).toBe(
      reference.querySelector('[data-slot="scroll-area-scrollbar"]')!.className,
    );
  });

  it("combines Background shells and Descendants cleanly in Running tab and lets user select a platform descendant", () => {
    const onSelectAgent = vi.fn();
    renderDock({
      shells: [makeShell(1, "pytest tests/unit -q")],
      descendants: [
        makeDescendant({ alias: "42", label: "Code reviewer" }),
        makeDescendant({ key: "ext:1", agent: undefined, alias: null, label: "Observed helper", harness: "antigravity" }),
      ],
      onSelectAgent,
    });

    fireEvent.click(screen.getByTestId("dock-tab-running"));
    const panel = screen.getByTestId("dock-panel-running");
    expect(within(panel).getByText("Background shells")).toBeTruthy();
    expect(within(panel).getByText("Descendants")).toBeTruthy();
    const shellsSection = within(panel).getByRole("region", { name: "Background shells" });
    expect(shellsSection.querySelectorAll("svg")).toHaveLength(0);
    expect(within(panel).getByText("pytest tests/unit -q")).toBeTruthy();
    expect(within(panel).getByText("2m")).toBeTruthy();
    expect(panel.textContent).not.toContain("Running");
    expect(panel.textContent).not.toContain("Antigravity session");
    expect(panel.innerHTML).not.toContain("border-l-2");
    expect(panel.querySelectorAll("[data-testid=working-ring]")).toHaveLength(0);

    fireEvent.click(within(panel).getByRole("button", { name: /#42\s*Code reviewer/ }));
    expect(onSelectAgent).toHaveBeenCalledWith(CHILD_AGENT);
  });

  it("renders read-only Pending messages with quotes and file cards and without Cancel button", () => {
    renderDock({
      pendingMessages: [
        makePending({
          id: 1,
          content: "check this",
          quote: makeQuote(),
          files: [{ name: "report.pdf", size: 2048, content_type: "application/pdf", url: "host-attachment:a:0:f1" }],
        }),
        makePending({
          id: 2,
          content: "[files]",
          files: [{ name: "data.csv", size: 512, content_type: "text/csv", url: "host-attachment:a:0:f2" }],
        }),
      ],
    });
    fireEvent.click(screen.getByTestId("dock-tab-pending"));
    const panel = screen.getByTestId("dock-panel-pending");
    expect(within(panel).getByTestId("pending-quote").textContent).toContain("↳ Quoted Agent 7:");
    expect(within(panel).getByText("check this")).toBeTruthy();
    expect(within(panel).getByText("report.pdf")).toBeTruthy();
    expect(within(panel).getByText("data.csv")).toBeTruthy();
    expect(within(panel).queryByText("[files]")).toBeNull();
    expect(panel.innerHTML).not.toContain("border-l-2");
    expect(within(panel).queryByRole("button", { name: /cancel/i })).toBeNull();
  });

  it("prioritizes and expands Questions on arrival without erasing Steps tab, preserving drafts across collapse and tab switches", () => {
    const q1 = makeQuestion(1);
    const q2 = makeQuestion(2);
    const steps = makeSteps();
    const { rerender } = renderDock({ steps, questions: [] });

    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();

    rerender(
      <UnifiedComposerDock
        agentId={AGENT_A}
        steps={steps}
        questions={[q1, q2]}
        answerQuestions={() => Promise.resolve({ kind: "settled" as const })}
        onQuestionsSettled={() => undefined}
        onQuestionsChanged={() => undefined}
      />,
    );

    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("open");
    expect(screen.getByTestId("dock-tab-questions").getAttribute("aria-selected")).toBe("true");
    expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();

    const input = () => screen.getByRole<HTMLTextAreaElement>("textbox");
    expect(input().closest('[data-slot="scroll-area-viewport"]')!.className).toContain(QUESTION_REGION_MAX_HEIGHT_CLASS);
    fireEvent.change(input(), { target: { value: "First answer" } });
    fireEvent.click(screen.getByRole("button", { name: "Next question" }));
    fireEvent.change(input(), { target: { value: "Second answer" } });

    // Switch to Steps and back: drafts and selected question survive.
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    expect(screen.getByTestId("dock-panel-steps")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();

    fireEvent.click(screen.getByTestId("dock-tab-questions"));
    expect(input().value).toBe("Second answer");

    // Collapse while on Questions hides body and Submit button, keeps tab bar.
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
    expect(screen.queryByRole("button", { name: "Submit" })).toBeNull();
    expect(screen.getByTestId("dock-tab-steps").textContent).toBe("Steps1/5");

    // Reopen restores draft.
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    expect(input().value).toBe("Second answer");
    fireEvent.click(screen.getByRole("button", { name: "Previous question" }));
    expect(input().value).toBe("First answer");
  });

  it("resets active tab and respects per-agent collapsed state when switching agents", () => {
    const q = [makeQuestion(1)];
    const steps = makeSteps();
    const dockElement = (agentId: AgentUuid, qList: PendingQuestion[]) => (
      <UnifiedComposerDock
        key={agentId}
        agentId={agentId}
        questions={qList}
        steps={steps}
        answerQuestions={() => Promise.resolve({ kind: "settled" as const })}
        onQuestionsSettled={() => undefined}
        onQuestionsChanged={() => undefined}
      />
    );
    const { rerender } = renderWithProviders(dockElement(AGENT_A, q), { wallNow: () => WALL_NOW });
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("open");
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");

    // Switching to agent B starts expanded for B's open question.
    rerender(dockElement(AGENT_B, [{ ...q[0], id: 9 }]));
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("open");

    // Returning to agent A respects A's explicit collapse even when questions arrive.
    rerender(dockElement(AGENT_A, q));
    expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
  });

  // meiva:note
  // Regression: the Background shells tab showed a gray pill whether the dock was open
  // or closed, so it always looked selected. Only the tab whose panel is open is selected.
  it("marks no tab selected while the dock is collapsed and only the open panel's tab while expanded", () => {
    renderDock({ shells: [makeShell(1)], pendingMessages: [makePending({ id: 1, content: "follow up" })] });
    const dock = screen.getByTestId("composer-dock");
    const running = screen.getByTestId("dock-tab-running");
    const pending = screen.getByTestId("dock-tab-pending");
    const selectedTabs = () => within(dock).getAllByRole("tab").filter((tab) => tab.getAttribute("aria-selected") === "true");
    const pills = () => within(dock).getAllByRole("tab").filter((tab) => tab.classList.contains("bg-accent"));

    expect(dock.getAttribute("data-composer-dock")).toBe("closed");
    expect(selectedTabs()).toEqual([]);
    expect(pills()).toEqual([]);

    fireEvent.click(running);
    expect(dock.getAttribute("data-composer-dock")).toBe("open");
    expect(selectedTabs()).toEqual([running]);
    expect(pills()).toEqual([running]);

    fireEvent.click(pending);
    expect(selectedTabs()).toEqual([pending]);
    expect(pills()).toEqual([pending]);

    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    expect(dock.getAttribute("data-composer-dock")).toBe("closed");
    expect(selectedTabs()).toEqual([]);
    expect(pills()).toEqual([]);

    // Clicking the last tab on a closed dock opens its panel again.
    fireEvent.click(pending);
    expect(dock.getAttribute("data-composer-dock")).toBe("open");
    expect(selectedTabs()).toEqual([pending]);
  });

  // meiva:note
  // The dock sits on the composer, never floating over it with a shadow.
  // The dock is in flow (no fixed height, no absolutely placed card), so an open panel grows the
  // measured bottom dock and the timeline keeps the tail above it.
  it("is a grounded, in-flow card resting on the composer's rule with no drop shadow", () => {
    renderDock({ shells: [makeShell(1)] });
    const dock = screen.getByTestId("composer-dock");
    const card = screen.getByTestId("composer-dock-card");
    expect(dock.contains(card)).toBe(true);
    for (const element of [dock, card]) {
      expect(element.className).not.toMatch(/(^|\s)(dark:)?shadow(-|\s|$)/);
      expect(element.className).not.toMatch(/(^|\s)(absolute|fixed)(\s|$)/);
      expect(element.className).not.toMatch(/(^|\s)h-\[/);
    }
    expect(Array.from(card.classList)).toEqual(expect.arrayContaining(["rounded-t-xl", "border", "border-b-0"]));
    expect(Array.from(dock.classList)).toContain("-mb-0.5");

    fireEvent.click(screen.getByTestId("dock-tab-running"));
    const panel = screen.getByTestId("dock-panel-running");
    expect(card.contains(panel)).toBe(true);
    expect(card.className).not.toMatch(/(^|\s)(absolute|fixed)(\s|$)/);
  });

  it("shows failed question queue notice without dropping stale questions", () => {
    renderDock({ questions: [makeQuestion(1)], questionsFailed: true });
    expect(screen.getByRole("status").textContent).toBe("Could not load pending questions.");
    expect(screen.getByTestId("dock-tab-questions")).toBeTruthy();
  });
});

describe("UnifiedComposerDock strip spacing", () => {
  it("packs the toggle and tabs tightly", () => {
    renderDock({ shells: [makeShell(1)], pendingMessages: [makePending({ id: 1 })] });
    const toggle = screen.getByTestId("composer-dock-toggle");
    expect(Array.from(toggle.classList)).toEqual(expect.arrayContaining(["h-7", "w-7"]));
    expect(Array.from(toggle.parentElement!.classList)).toContain("gap-0.5");
    for (const tab of screen.getAllByRole("tab")) expect(Array.from(tab.classList)).toContain("px-1.5");
  });
});

describe("UnifiedComposerDock pending arrivals", () => {
  const base: UnifiedComposerDockProps = { agentId: AGENT_A, shells: [makeShell(1)] };
  const queued = (...ids: number[]) => ids.map((id) => makePending({ id, content: `queued ${id}` }));
  const mount = (props: Partial<UnifiedComposerDockProps> = {}) => {
    const view = renderDock({ ...base, ...props });
    return (next: Partial<UnifiedComposerDockProps>) => view.rerender(
      <UnifiedComposerDock {...base} {...props} {...next} />,
    );
  };
  const dockState = () => screen.getByTestId("composer-dock").dataset.composerDock;
  const selected = () => screen.queryByRole("tab", { selected: true })?.dataset.testid;
  const toggle = () => fireEvent.click(screen.getByTestId("composer-dock-toggle"));

  it("opens a collapsed dock on Pending when a message joins the queue", () => {
    const update = mount();
    expect(dockState()).toBe("closed");
    update({ pendingMessages: queued(1) });
    expect(dockState()).toBe("open");
    expect(selected()).toBe("dock-tab-pending");
    expect(screen.getByTestId("dock-panel-pending").textContent).toContain("queued 1");
  });

  it("stays collapsed by hand until another message arrives", () => {
    const update = mount();
    update({ pendingMessages: queued(1) });
    toggle();
    update({ pendingMessages: queued(1) });
    expect(dockState()).toBe("closed");
    update({ pendingMessages: [] });
    update({ pendingMessages: queued(1) });
    expect(dockState()).toBe("closed");
    update({ pendingMessages: queued(1, 2) });
    expect(dockState()).toBe("open");
  });

  it("leaves messages queued before the conversation loaded collapsed", () => {
    const update = mount({ pendingReady: false });
    update({ pendingReady: true, pendingMessages: queued(1) });
    expect(dockState()).toBe("closed");
    update({ pendingReady: true, pendingMessages: queued(1, 2) });
    expect(dockState()).toBe("open");
  });

  it("collapses again once the queue drains, with other tabs still present", () => {
    const update = mount({ steps: makeSteps() });
    update({ pendingMessages: queued(1, 2) });
    update({ pendingMessages: queued(2) });
    expect(dockState()).toBe("open");
    update({ pendingMessages: [] });
    expect(dockState()).toBe("closed");
  });

  it("stays open after a drain when the user switched tabs", () => {
    const update = mount();
    update({ pendingMessages: queued(1) });
    fireEvent.click(screen.getByTestId("dock-tab-running"));
    update({ pendingMessages: [] });
    expect(dockState()).toBe("open");
  });

  it("stays open after a drain when the user had opened it", () => {
    const update = mount();
    toggle();
    update({ pendingMessages: queued(1) });
    update({ pendingMessages: [] });
    expect(dockState()).toBe("open");
  });

  it("stays open after a drain when the user reopened it", () => {
    const update = mount();
    update({ pendingMessages: queued(1) });
    toggle();
    toggle();
    update({ pendingMessages: [] });
    expect(dockState()).toBe("open");
  });

  it("stays open after a drain when a question has opened it", () => {
    const update = mount();
    update({ pendingMessages: queued(1) });
    update({ pendingMessages: queued(1), questions: [makeQuestion(1)] });
    update({ pendingMessages: [], questions: [makeQuestion(1)] });
    expect(dockState()).toBe("open");
  });

  it("keeps an open Questions tab selected", () => {
    const update = mount({ questions: [makeQuestion(1)] });
    expect(selected()).toBe("dock-tab-questions");
    update({ pendingMessages: queued(1) });
    expect(selected()).toBe("dock-tab-questions");
  });
});

describe("UnifiedComposerDock pending attachments", () => {
  const host = { agent: "a", readAttachment: () => Promise.resolve(new Blob(["x"])) };
  const upload = (name: string, content_type: string) => ({
    name, content_type, size: 2048, url: `host-attachment:a:${name}`,
  });
  const images = ["one.png", "two.png", "three.png"].map((name) => upload(name, "image/png"));

  function openPanel(message: Partial<PendingChatMessage>) {
    renderDock({ host, pendingMessages: [makePending({ id: 1, ...message })] });
    fireEvent.click(screen.getByTestId("dock-tab-pending"));
    return screen.getByTestId("dock-panel-pending");
  }

  async function thumbnails(panel: HTMLElement, count: number) {
    await waitFor(() => expect(within(panel).queryAllByTestId("attach-thumbnail")).toHaveLength(count));
    expect(within(panel).queryByTestId("attachment-loading")).toBeNull();
  }
  const cards = (panel: HTMLElement) => within(panel).queryAllByTestId("timeline-upload-file");

  it("draws each of three images once, as a thumbnail and not as a file card", async () => {
    const panel = openPanel({ content: "look at these", files: images });
    await thumbnails(panel, 3);
    expect(panel.querySelectorAll("img")).toHaveLength(3);
    expect(cards(panel)).toHaveLength(0);
    for (const image of images) expect(within(panel).queryByText(image.name)).toBeNull();
  });

  it("draws an image as a thumbnail and any other file as one card", async () => {
    const panel = openPanel({ files: [upload("one.png", "image/png"), upload("report.pdf", "application/pdf")] });
    await thumbnails(panel, 1);
    expect(cards(panel)).toHaveLength(1);
    expect(within(panel).getAllByText("report.pdf")).toHaveLength(1);
    expect(within(panel).queryByText("one.png")).toBeNull();
  });

  it("draws no attachment row for a message without attachments", () => {
    const panel = openPanel({ content: "text only" });
    expect(within(panel).getByTestId("pending-text").textContent).toBe("text only");
    expect(within(panel).queryByTestId("pending-attachments")).toBeNull();
  });

  it.each(["", "[image]", "[files]"])("draws no text line for attachments sent with body %j", async (content) => {
    const panel = openPanel({ content, files: images });
    await thumbnails(panel, 3);
    expect(within(panel).queryByTestId("pending-text")).toBeNull();
  });

  it("keeps a long body on its own truncated line above the attachments", async () => {
    const content = `${"a very long first line ".repeat(30)}\nand a second line`;
    const panel = openPanel({ content, files: images });
    await thumbnails(panel, 3);
    const text = within(panel).getByTestId("pending-text");
    expect(text.textContent).toBe(content);
    expect(text.className).toContain("truncate");
    expect(text.nextElementSibling).toBe(within(panel).getByTestId("pending-attachments"));
  });
});
