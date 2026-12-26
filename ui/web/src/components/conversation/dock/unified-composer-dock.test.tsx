import { cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import { useState } from "react";
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from "vitest";

import { preloadChatMarkdown } from "@/components/content/markdown";
import type { DescendantNode } from "@/lib/agents/descendants";
import type {
  AgentStepsSnapshot,
  AgentUuid,
  LiveShell,
  PendingChatMessage,
  PendingQuestion,
  Quote,
  StepItem,
} from "@/lib/contracts/types";
import { fakeBrowser, type FakeBrowser } from "@/lib/browser/testing";
import { useStore } from "@/lib/state/store";
import { renderWithProviders } from "@/test-support/render";

import { userPending } from "./dock-panels";
import { UnifiedComposerDock, type UnifiedComposerDockProps } from "./unified-composer-dock";

const WALL_NOW = Date.parse("2026-12-21T12:00:00Z");
const AGENT_A = "0190a000-0000-7000-8000-00000045a111" as AgentUuid;
const CHILD_AGENT = "0190a000-0000-7000-8000-00000045a333" as AgentUuid;

beforeAll(preloadChatMarkdown);
beforeEach(() => {
  useStore.setState({ questionDrafts: {} });
  window.sessionStorage.clear();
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

function makeDescendant(over: Partial<DescendantNode> = {}): DescendantNode {
  return {
    key: CHILD_AGENT,
    agent: CHILD_AGENT,
    alias: "99",
    label: "Background worker session",
    working: true,
    liveness: "working",
    node: "mini",
    harness: "claude_code",
    shellsCount: 0,
    schedulesCount: 0,
    descendantsCount: 0,
    shells: [],
    schedules: [],
    children: [],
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
  it("lists descendants as a tree in their own tab and opens only the Meiva ones", () => {
    const onSelectAgent = vi.fn();
    renderDock({
      shells: [makeShell(1, "pytest tests/unit -q")],
      descendants: [
        makeDescendant({
          alias: "42",
          label: "Code reviewer",
          children: [makeDescendant({ key: "ext:1", agent: undefined, alias: null, label: "Observed helper", harness: "antigravity" })],
        }),
      ],
      descendantCount: 3,
      onSelectAgent,
    });

    fireEvent.click(screen.getByTestId("dock-tab-descendants"));
    const panel = screen.getByTestId("dock-panel-descendants");
    const parent = within(panel).getByRole("button", { name: /#42 · Code reviewer/ }).closest("li")!;
    expect(within(parent).getByText("Observed helper")).toBeTruthy();
    expect(within(panel).queryByRole("button", { name: /Observed helper/ })).toBeNull();
    expect(within(panel).queryByText(/\bmore\b/)).toBeNull();

    fireEvent.click(within(panel).getByRole("button", { name: /#42 · Code reviewer/ }));
    expect(onSelectAgent).toHaveBeenCalledWith(CHILD_AGENT);
  });

  it("renders all descendants inside the scrollable panel without an N more footer", () => {
    const many = Array.from({ length: 16 }, (_, idx) =>
      makeDescendant({
        key: `ext:${idx + 1}`,
        agent: undefined,
        alias: String(idx + 1),
        label: `Worker ${idx + 1}`,
      }),
    );
    renderDock({ descendants: many, descendantCount: many.length });

    fireEvent.click(screen.getByTestId("dock-tab-descendants"));
    const panel = screen.getByTestId("dock-panel-descendants");
    expect(within(panel).getAllByRole("listitem")).toHaveLength(16);
    expect(within(panel).getByText("#16 · Worker 16")).toBeTruthy();
    expect(within(panel).queryByText(/\bmore\b/)).toBeNull();
  });

  it("leaves what a descendant started to that descendant's row", () => {
    const busy = makeDescendant({ shellsCount: 1, schedulesCount: 2 });
    const { rerender } = renderDock({ descendants: [busy], descendantCount: 1 });
    expect(screen.queryByTestId("dock-tab-shells")).toBeNull();
    expect(screen.queryByTestId("dock-tab-schedules")).toBeNull();
    fireEvent.click(screen.getByTestId("dock-tab-descendants"));
    const tree = screen.getByTestId("descendant-tree");
    expect(within(tree).getByText("1 running shell").className).toContain("sr-only");
    expect(within(tree).getByText("2 active schedules").className).toContain("sr-only");

    rerender(<UnifiedComposerDock agentId={AGENT_A} shells={[makeShell(1)]} descendants={[busy]} descendantCount={1} />);
    expect(screen.getByTestId("dock-tab-shells").getAttribute("aria-label")).toBe("1 running shell");
    expect(screen.getByTestId("dock-tab-shells").getAttribute("title")).toBe("Background Shells");
    expect(screen.queryByTestId("dock-tab-schedules")).toBeNull();
  });

  it("shows an Agent's schedules when it has no other activity, and opens on them when asked", () => {
    const onFocusSettled = vi.fn();
    renderDock({
      pendingMessages: [makePending({ id: 1, content: "follow up" })],
      schedules: [{
        id: 1, external_id: null, source: "platform", name: "Nightly report", status: "scheduled",
        trigger_kind: "every", interval_seconds: 3600, cron_expr: null, run_at: null, timezone: null,
        next_launch_at: null,
      }],
      focusSection: "schedules",
      onFocusSettled,
    });

    expect(screen.getByTestId("dock-tab-schedules").getAttribute("aria-label")).toBe("1 active schedule");
    expect(screen.getByTestId("dock-tab-schedules").getAttribute("aria-selected")).toBe("true");
    const section = screen.getByRole("region", { name: "Schedules" });
    expect(within(section).getByText("Nightly report")).toBeTruthy();
    expect(document.activeElement).toBe(section);
    expect(onFocusSettled).toHaveBeenCalledOnce();
  });

  it("drops a request for activity the Agent no longer has, so it cannot open the dock later", () => {
    const schedule = {
      id: 1, external_id: null, source: "platform", name: "Nightly report", status: "scheduled",
      trigger_kind: "every", interval_seconds: 3600, cron_expr: null, run_at: null, timezone: null,
      next_launch_at: null,
    } as const;
    function Parent({ schedules }: Pick<UnifiedComposerDockProps, "schedules">) {
      const [focus, setFocus] = useState<UnifiedComposerDockProps["focusSection"]>("schedules");
      return (
        <UnifiedComposerDock
          agentId={AGENT_A} shells={[makeShell(1)]} schedules={schedules}
          focusSection={focus} onFocusSettled={() => setFocus(undefined)}
        />
      );
    }
    const view = renderWithProviders(<Parent />, { wallNow: () => WALL_NOW });
    view.rerender(<Parent schedules={[schedule]} />);

    expect(screen.getByTestId("dock-tab-schedules").getAttribute("aria-selected")).toBe("false");
    expect(screen.queryByRole("region", { name: "Schedules" })).toBeNull();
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
    expect(within(panel).getByTestId("pending-quote").textContent).toContain("Quoted · Agent 7");
    expect(within(panel).getByText("check this")).toBeTruthy();
    expect(within(panel).getByText("report.pdf")).toBeTruthy();
    expect(within(panel).getByText("data.csv")).toBeTruthy();
    expect(within(panel).queryByText("[files]")).toBeNull();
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

  // meiva:note
  // Regression: the Background shells tab showed a gray pill whether the dock was open
  // or closed, so it always looked selected. Only the tab whose panel is open is selected.
  it("marks no tab selected while the dock is collapsed and only the open panel's tab while expanded", () => {
    renderDock({ shells: [makeShell(1)], pendingMessages: [makePending({ id: 1, content: "follow up" })] });
    const dock = screen.getByTestId("composer-dock");
    const running = screen.getByTestId("dock-tab-shells");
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

  it("hides the Questions tab and renders no load-failure notice when there are no open questions", () => {
    const view = renderDock({ shells: [makeShell(1)] });
    expect(screen.queryByTestId("dock-tab-questions")).toBeNull();
    expect(screen.queryByText("Could not load pending questions.")).toBeNull();
    expect(screen.queryByRole("status")).toBeNull();

    view.rerender(<UnifiedComposerDock agentId={AGENT_A} questions={[makeQuestion(1)]} />);
    expect(screen.getByTestId("dock-tab-questions")).toBeTruthy();
    expect(screen.queryByText("Could not load pending questions.")).toBeNull();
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

  it("opens a collapsed dock on Pending when a message joins the queue", () => {
    const update = mount();
    expect(dockState()).toBe("closed");
    update({ pendingMessages: queued(1) });
    expect(dockState()).toBe("open");
    expect(selected()).toBe("dock-tab-pending");
    expect(screen.getByTestId("dock-panel-pending").textContent).toContain("queued 1");
  });

  it("collapses again once the queue drains, with other tabs still present", () => {
    const update = mount({ steps: makeSteps() });
    update({ pendingMessages: queued(1, 2) });
    update({ pendingMessages: queued(2) });
    expect(dockState()).toBe("open");
    update({ pendingMessages: [] });
    expect(dockState()).toBe("closed");
  });

  it("keeps an open Questions tab selected", () => {
    const update = mount({ questions: [makeQuestion(1)] });
    expect(selected()).toBe("dock-tab-questions");
    update({ pendingMessages: queued(1) });
    expect(selected()).toBe("dock-tab-questions");
  });
});

describe("UnifiedComposerDock kept view", () => {
  const visit = (browser: FakeBrowser, props: Partial<UnifiedComposerDockProps>) => {
    const element = (next: Partial<UnifiedComposerDockProps>) => (
      <UnifiedComposerDock
        agentId={AGENT_A}
        answerQuestions={() => Promise.resolve({ kind: "settled" as const })}
        onQuestionsSettled={() => undefined}
        onQuestionsChanged={() => undefined}
        {...next}
      />
    );
    const view = renderWithProviders(element(props), { browser, wallNow: () => WALL_NOW });
    return { leave: view.unmount, update: (next: Partial<UnifiedComposerDockProps>) => view.rerender(element({ ...props, ...next })) };
  };
  const dockState = () => screen.getByTestId("composer-dock").dataset.composerDock;
  const selected = () => screen.queryByRole("tab", { selected: true })?.dataset.testid;
  const loaded = { questions: [], steps: makeSteps(), shells: [makeShell(1)] };
  const emptySteps = makeSteps({ goal: null, steps: [] });

  it("opens an Agent's dock on the tab it was left on, and leaves the other Agents' docks alone", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, loaded);
    fireEvent.click(screen.getByTestId("dock-tab-shells"));
    first.leave();

    const other = visit(browser, { ...loaded, agentId: CHILD_AGENT });
    expect(dockState()).toBe("closed");
    other.leave();

    visit(browser, loaded);
    expect(dockState()).toBe("open");
    expect(selected()).toBe("dock-tab-shells");
  });

  it("keeps a dock closed that was closed over open questions", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, { ...loaded, questions: [makeQuestion(1)] });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    first.leave();

    visit(browser, { ...loaded, questions: [makeQuestion(1)] });
    expect(dockState()).toBe("closed");
  });

  it("opens on Questions for one that was asked while the reader was away", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, { ...loaded, questions: [makeQuestion(1)] });
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    first.leave();

    const back = visit(browser, { ...loaded, questions: undefined });
    expect(dockState()).toBe("closed");
    back.update({ questions: [makeQuestion(1), makeQuestion(2)] });
    expect(dockState()).toBe("open");
    expect(selected()).toBe("dock-tab-questions");
  });

  it("keeps the questions collapsed for an Agent whose questions were collapsed", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, { ...loaded, questions: [makeQuestion(1)] });
    fireEvent.click(screen.getByTestId("composer-dock-toggle"));
    first.leave();

    visit(browser, { ...loaded, questions: [makeQuestion(2)] });
    expect(dockState()).toBe("closed");
  });

  it("stays closed until the open tab's content has loaded, instead of showing another tab", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, loaded);
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    first.leave();

    const back = visit(browser, { ...loaded, questions: undefined, steps: undefined });
    expect(dockState()).toBe("closed");
    back.update({ questions: [] });
    expect(dockState()).toBe("closed");
    back.update({ questions: [], steps: makeSteps() });
    expect(dockState()).toBe("open");
    expect(selected()).toBe("dock-tab-steps");
  });

  it("stays closed for later work once everything it showed has ended while away", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, loaded);
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    first.leave();

    const back = visit(browser, { questions: [], steps: emptySteps });
    expect(screen.queryByTestId("composer-dock")).toBeNull();
    back.update({ shells: [makeShell(2)] });
    expect(dockState()).toBe("closed");
  });

  it("closes a dock that a queued message opened once the queue has drained while away", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, loaded);
    first.update({ pendingMessages: [makePending({ id: 1 })] });
    expect(selected()).toBe("dock-tab-pending");
    first.leave();

    visit(browser, loaded);
    expect(dockState()).toBe("closed");
  });

  it("still opens on the activity a click asked for", () => {
    const browser = fakeBrowser({ session: {} });
    const first = visit(browser, loaded);
    fireEvent.click(screen.getByTestId("dock-tab-steps"));
    first.leave();

    visit(browser, { ...loaded, focusSection: "shells" });
    expect(selected()).toBe("dock-tab-shells");
  });
});

describe("UnifiedComposerDock pending attachments", () => {
  const host = { agent: "a", readAttachment: () => Promise.resolve(new Blob(["x"])) };
  const upload = (name: string, content_type: string) => ({
    name, content_type, size: 2048, url: `host-attachment:a:${name}`,
  });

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

  it("draws an image as a thumbnail and any other file as one card", async () => {
    const panel = openPanel({ files: [upload("one.png", "image/png"), upload("report.pdf", "application/pdf")] });
    await thumbnails(panel, 1);
    expect(cards(panel)).toHaveLength(1);
    expect(within(panel).getAllByText("report.pdf")).toHaveLength(1);
    expect(within(panel).queryByText("one.png")).toBeNull();
  });
});
