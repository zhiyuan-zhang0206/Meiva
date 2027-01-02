// meiva:note
// HomePage tests — the surface renders from its props, so a test steers the
// values it wants through `hooksState` and watches the stand-ins `page-test-mock.tsx`
// supplies (send asks the timeline to stay with a follower, handleSend errors
// bubble to toast, composerMode tri-state). No module is replaced.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
import { act, fireEvent, screen, within } from "@testing-library/react";
import { useCallback, useState, type ComponentProps } from "react";
import { ApiProvider, LiveChatViewProvider, useLiveChatView, type LiveContinuationView } from "@/lib/transport/transport-context";
import { createHostApi } from "@/lib/transport/host/api";
import type { HttpTransport } from "@/lib/transport/transport";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { AgentSidebar } from "@/components/agent-sidebar";
import { preloadChatMarkdown } from "@/components/content/markdown";
import type { NewAgentView } from "@/components/new-agent";
import { ItemView } from "@/components/timeline/item";
import { useConversationSelection } from "@/lib/agents/use-conversation-selection";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import type { AgentUuid, BackendTimelineItem, LiveConversationLink } from "@/lib/contracts/types";
import { BREAKPOINT_LG_PX, BREAKPOINT_MD_PX } from "@/lib/layout/breakpoint";
import { fakeBrowser } from "@/test-support/browser";
import { HeaderBar } from "@/components/shell/header-bar";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { useStore } from "@/lib/state/store";
import { cleanupHomePageTest, HomePageBound as HomePage, homePageProps, hooksState, HomePageView, makeContinuation, makeItem, resetHomePageTestState, wrap } from "./page-test-mock";
import { LiveChat } from "./live-conversation";
import { asListStream, isListPath } from "@/lib/transport/host/tests/agent-list";

afterEach(cleanupHomePageTest);
beforeEach(resetHomePageTestState);

function liveRosterApi(roster: () => Promise<Response>, respond?: HttpTransport["fetch"]) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, options) => {
    if (path === "/api/auth/check") return Promise.resolve(Response.json({ authenticated: true }));
    if (isListPath(path)) return roster().then((response) => asListStream(response, path, options.signal));
    if (respond) return respond(path.replace(/[?&]host=[^&]*/, ""), options);
    throw new Error(`Unexpected live Chat request: ${path}`);
  });
  return createHostApi({ fetch }, vi.fn(), () => "http://localhost:3000");
}

it("reconnects the Agent list after it failed", async () => {
  const roster = vi.fn<() => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ detail: "Roster unavailable" }, { status: 503 }))
    .mockRejectedValueOnce(new TypeError("Network connection lost"))
    .mockResolvedValueOnce(Response.json({ agents: [], unavailable_hosts: [] }));
  const api = liveRosterApi(roster);
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: true });

  function SelectedChat() {
    const live = useLiveChatView();
    return <HomePageView {...homePageProps()} selectedAddress={305} liveRoster={live ?? undefined} />;
  }
  vi.useFakeTimers();
  try {
    wrap(<ApiProvider api={api}>
      <LiveChat client={api.liveChat}><SelectedChat /></LiveChat>
    </ApiProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(screen.getByText("Could not load live conversations.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    expect(roster).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(roster).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
    expect(screen.getByText("This conversation is unavailable.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(roster).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it("retries a failed first read of a conversation on the reconnect schedule, then says so and offers a retry", async () => {
  const row = {
    agent: "0190a000-0000-7000-8000-00000045a121", alias: "305", node: "main-mini",
    harness: "claude_code", capabilities: { stop: true },
  };
  let reachable = false;
  const timeline = vi.fn(() => Promise.resolve(reachable
    ? Response.json({ head_seq: "0", head_rev: "0", items: [], next_before_seq: null, next_after_seq: null, active_turn_id: null, run_status: "idle", server_now: "2026-12-21T00:00:00Z" })
    : Response.json({}, { status: 503 })));
  const api = liveRosterApi(() => Promise.resolve(Response.json({ agents: [row], unavailable_hosts: [] })), (path) => {
    if (path.includes("/timeline?")) return timeline();
    if (path.endsWith("/questions")) return Promise.resolve(Response.json({ open: [] }));
    if (path.endsWith("/steps")) return Promise.resolve(Response.json({ goal: null, steps: [], updated_at: null, max_visible_items: 6 }));
    return Promise.resolve(new Response(null, { status: 403 }));
  });
  await api.checkAuth();
  const previousSelection = useStore.getState().activeId;
  useStore.getState().setActiveId(305);

  function SelectedChat() {
    const live = useLiveChatView();
    const continuation = live?.continuation;
    return <HomePageView {...homePageProps()} selectedAddress={305}
      continuation={continuation && { ...continuation, answerQuestions: undefined }}
      liveRoster={live ?? undefined} />;
  }

  vi.useFakeTimers();
  try {
    wrap(<ApiProvider api={api}>
      <LiveChat client={api.liveChat}><SelectedChat /></LiveChat>
    </ApiProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(timeline).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(timeline).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000 + 4_000 + 50); });
    expect(timeline).toHaveBeenCalledTimes(4);
    expect(screen.getByText("Could not load this conversation.")).toBeTruthy();

    reachable = true;
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(timeline).toHaveBeenCalledTimes(5);
    expect(screen.queryByText("Could not load this conversation.")).toBeNull();
  } finally {
    useStore.getState().setActiveId(previousSelection);
    vi.useRealTimers();
  }
});

describe("HomePage top-level render", () => {
  it("derives the composer mode and the timeline's turn signal from the conversation", () => {
    const view = wrap(<HomePage selectedAddress={305} continuation={makeContinuation()} />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("idle");
    expect(screen.getByTestId("timeline").getAttribute("data-turn-active")).toBe("0");
    view.rerender(<HomePage selectedAddress={305} continuation={makeContinuation({ hasActiveWork: true, canStop: true })} />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("busy");
    expect(screen.getByTestId("timeline").getAttribute("data-turn-active")).toBe("1");
    view.rerender(<HomePage selectedAddress={305} continuation={makeContinuation({ canSend: false })} />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("disabled");
  });
  // meiva:note
  // A size change is reported after layout and before paint. A render left for later would paint one
  // frame with the dock at its new height and the messages still at the old one.
  // meiva:link ui/web/src/docs/frontend-components/timeline-view/send-anchor.md
  it("hands the timeline a new dock height in the same frame, as the dock grows and shrinks", () => {
    const { browser } = wrap(<HomePage selectedAddress={305} continuation={makeContinuation()} />);
    const dock = screen.getByTestId("composer-bottom-dock");
    let height = 0;
    Object.defineProperty(dock, "offsetHeight", { configurable: true, get: () => height });
    for (height of [260, 44]) {
      // Not in `act`, which would flush a render that a browser leaves for after the paint.
      browser.sizeWatches.find(({ target }) => target === dock)?.fire();
      expect(screen.getByTestId("timeline").getAttribute("data-bottom-overlay")).toBe(String(height));
    }
  });
  it("ignores a continuation for another address than the selected one", () => {
    wrap(<HomePage selectedAddress={306} continuation={makeContinuation()} />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("disabled");
    expect(screen.getByTestId("header-bar").getAttribute("data-label")).toBe("306");
    expect(screen.getByRole("status").textContent).toBe("This conversation is unavailable.");
  });
  it("sends the composer's text verbatim, commands included, as one message", () => {
    const submit = vi.fn().mockResolvedValue(true);
    wrap(<HomePage selectedAddress={305} continuation={makeContinuation({ submit })} />);
    fireEvent.click(screen.getByTestId("composer-send-multi"));
    fireEvent.click(screen.getByTestId("composer-send-plain"));
    expect(submit.mock.calls).toEqual([
      ["/compact /update", [], "test-client-message-id", undefined],
      ["plain text", [], "test-client-message-id", undefined],
    ]);
  });

  it("timeline surface is full-bleed; content column capped and centered", () => {
    wrap(<HomePage />);
    const surface = screen.getByTestId("timeline-surface");
    expect(surface.className).toContain("relative");
    expect(surface.className).toContain(FLEX_1);
    expect(surface.className).toContain(MIN_H_0);
    // The surface must BE a flex container (display:flex + column) — flex-1
    // alone only sets flex-grow/shrink/basis, and without display:flex the
    // height chain breaks: the ScrollArea grows to content height, the
    // viewport has nothing to scroll, the timeline freezes (the
    // v0.1.30 mobile-scroll regression).
    expect(surface.className.split(" ")).toContain(FLEX);
    expect(surface.className.split(" ")).toContain(FLEX_COL);
    // min-w-0: the surface is a flex item of the page section. Without it,
    // min-width:auto resolves to the composer footer's min-content (~700px),
    // so on a mobile viewport the surface lays out wider than its
    // overflow-hidden section and the right side is clipped with no way to
    // scroll to it (the v0.1.39 mobile right-truncation report).
    expect(surface.className.split(" ")).toContain(MIN_W_0);
  });

  it("collapses and re-expands the left sidebar on desktop via the matching header buttons", () => {
    function Fixture() {
      const [sidebarOpen, setSidebarOpen] = useState(true);
      return (
        <HomePageView
          {...homePageProps()}
          AgentSidebar={AgentSidebar}
          HeaderBar={HeaderBar}
          sidebar={{ open: sidebarOpen, setOpen: setSidebarOpen }}
        />
      );
    }
    wrap(<Fixture />);
    expect(screen.getByTestId("sidebar-collapse")).toBeTruthy();
    expect(screen.queryByTestId("sidebar-toggle")).toBeNull();

    fireEvent.click(screen.getByTestId("sidebar-collapse"));
    expect(screen.queryByTestId("sidebar-collapse")).toBeNull();
    expect(screen.getByTestId("sidebar-toggle")).toBeTruthy();

    fireEvent.click(screen.getByTestId("sidebar-toggle"));
    expect(screen.getByTestId("sidebar-collapse")).toBeTruthy();
    expect(screen.queryByTestId("sidebar-toggle")).toBeNull();
  });

  it("keeps a restore button on the maximized right panel when the left sidebar is collapsed", () => {
    useWorkspaceFileStore.getState().setMaximized(true);
    try {
      const setSidebarOpen = vi.fn();
      const continuation = makeContinuation({ inspector: { node: "fixture-node", harness: "claude_code" } });
      wrap(
        <HomePage
          selectedAddress={305}
          continuation={continuation}
          sidebar={{ open: false, setOpen: setSidebarOpen }}
          contextPanel={{ open: true, setOpen: vi.fn() }}
        />,
      );
      const bar = screen.getByTestId("panel-bar");
      expect(bar.hasAttribute("data-window-leading-header")).toBe(true);
      fireEvent.click(screen.getByTestId("sidebar-toggle"));
      expect(setSidebarOpen).toHaveBeenCalledWith(true);
    } finally {
      useWorkspaceFileStore.getState().setMaximized(false);
    }
  });
});

it("unmounts the previous agent dock cleanly when switching agents and keeps a single dock", () => {
  const props = homePageProps();
  const agentA = makeContinuation({
    address: 101,
    agent: "0190a000-0000-7000-8000-000000000101",
    label: "Agent #101",
    inspector: {
      node: "fixture-node",
      harness: "claude_code",
      active_descendants_count: 1,
      shells: [{
        task_id: "shell-1",
        kind: "shell",
        source: "platform",
        status: "running",
        label: "dev server",
        inspectable: true,
      }],
      descendants: [{
        source: "harness",
        external_id: "worker-1",
        label: "Worker",
        status: "running",
        harness: "claude_code",
        node: "fixture-node",
        display_to_user: true,
        active_shells_count: 0,
        active_schedules_count: 0,
        active_descendants_count: 0,
        working: true,
      }],
    },
  });
  const agentBBase = makeContinuation({
    address: 202,
    agent: "0190a000-0000-7000-8000-000000000202",
    label: "Agent #202",
    steps: {
      goal: "Ship bug fix",
      steps: [
        { title: "Verify fix", status: "in_progress", status_changed_at: "2026-12-21T09:00:00Z" },
      ],
      updated_at: "2026-12-21T09:00:00Z",
      max_visible_items: 6,
    },
  });

  const view = wrap(<HomePageView {...props} selectedAddress={101} continuation={agentA} />);
  expect(screen.getAllByTestId("composer-dock")).toHaveLength(1);
  expect(screen.getByTestId("dock-tab-shells")).toBeTruthy();
  expect(screen.getByTestId("dock-tab-descendants")).toBeTruthy();

  view.rerender(<HomePageView {...props} selectedAddress={202} continuation={agentBBase} />);
  expect(screen.getAllByTestId("composer-dock")).toHaveLength(1);
  expect(screen.queryByTestId("dock-tab-shells")).toBeNull();
  expect(screen.queryByTestId("dock-tab-descendants")).toBeNull();
  expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();
});

it("closes a phone's Workbench when the view beneath it changes, unless the new view has a file open", () => {
  hooksState.isLarge = false;
  hooksState.isDesktop = false;
  const inspector = { node: "fixture-node", harness: "claude_code" };
  const first = makeContinuation({ address: 101, agent: "0190a000-0000-7000-8000-000000000101", inspector });
  const second = makeContinuation({ address: 202, agent: "0190a000-0000-7000-8000-000000000202", inspector });
  const workbench = () => screen.queryByRole("button", { name: "Back to conversation" });
  const open = () => fireEvent.click(screen.getByRole("button", { name: "Show workbench" }));

  const view = wrap(<HomePage selectedAddress={101} continuation={first} />);
  open();
  view.rerender(<HomePage selectedAddress={101} continuation={{ ...first }} />);
  expect(workbench()).toBeTruthy();

  view.rerender(<HomePage selectedAddress={202} continuation={second} />);
  expect(workbench()).toBeNull();
  view.rerender(<HomePage selectedAddress={101} continuation={first} />);
  expect(workbench()).toBeNull();

  // New Agent selects no conversation, and the Agent it creates is a new one.
  open();
  view.rerender(<HomePage selectedAddress={null} />);
  view.rerender(<HomePage selectedAddress={202} continuation={second} />);
  expect(workbench()).toBeNull();

  view.rerender(<HomePage selectedAddress={101} continuation={{ ...first, workspaceFile: { path: "src/app.py" } }} />);
  expect(workbench()).toBeTruthy();
});

it("opens question Markdown links in the conversation's Workbench", async () => {
  await preloadChatMarkdown();
  const absolute = "/tmp/reports/absolute.md";
  const relative = "./reports/relative.md";
  const home = "~/reports/home.md";
  const external = "https://example.com/report.md";
  const modified_at = "2026-12-13T08:00:00Z";
  const root = { kind: "workspace", path: "", agent_id: null } as const;
  const content = vi.fn((path: string) => Promise.resolve({
    path, root, name: path.split("/").at(-1) ?? path, extension: ".md",
    size: 100, binary: false, content: `Preview of ${path}`, modified_at,
  }));
  const workspace = { content, list: vi.fn(), preview: vi.fn(), url: vi.fn() };
  const receipt = makeItem({
    item_id: "1.0", kind: "system_note", note_type: "question_answer",
    payload: `Re: question #1 "Review [title file](${relative})"\n\nOptions:\n1. Review — [option file](${home})\n\nSelected: 1`,
  });

  function QuestionHistory({ items }: { items: readonly BackendTimelineItem[] }) {
    return (
      <section aria-label="Question history">
        {items.map((item) => <ItemView key={item.item_id} item={item} />)}
      </section>
    );
  }

  function QuestionChat() {
    const [workspaceFile, selectFile] = useState<LiveContinuationView["workspaceFile"]>();
    const [open, setOpen] = useState(false);
    const continuation = makeContinuation({
      inspector: { node: "fixture-node", harness: "claude_code" },
      workspace,
      workspaceFile,
      openWorkspaceFile: (path, lineRange, sourceItemId) => {
        selectFile(path === undefined ? undefined : { path, lineRange, sourceItemId });
      },
      pendingQuestions: [{
        id: 2, title: `Review [title file](${relative})`, created_at: modified_at,
        content: `[Body file](${absolute}) and [Website](${external})`,
        question: {
          type: "single_select", allow_other: false,
          options: [{ id: "review", label: "Review", description: `[Option file](${home})` }],
        },
      }],
      answerQuestions: () => Promise.resolve({ kind: "settled" }),
      refreshQuestions: () => Promise.resolve(),
      items: [receipt],
    });
    return (
      <LiveChatViewProvider value={{ agents: [], continuation, loading: false }}>
        <HomePage selectedAddress={305} continuation={continuation} contextPanel={{ open, setOpen }}
          TimelineView={QuestionHistory} />
      </LiveChatViewProvider>
    );
  }

  wrap(<QuestionChat />);
  const question = screen.getByTestId("composer-dock");
  const website = within(question).getByRole("link", { name: "Website" });
  expect(website.getAttribute("href")).toBe(external);
  expect(website.getAttribute("target")).toBe("_blank");
  expect(fireEvent.click(website)).toBe(true);
  expect(content).not.toHaveBeenCalled();

  async function openFile(surface: HTMLElement, label: string, path: string) {
    const link = within(surface).getByRole("link", { name: label });
    expect(link.getAttribute("href")).toBe("#workspace-file-view");
    fireEvent.click(link, { button: 0 });
    const viewer = await screen.findByTestId("workspace-file-view");
    expect(await within(viewer).findByText(`Preview of ${path}`)).toBeTruthy();
    expect(content).toHaveBeenLastCalledWith(path, expect.any(AbortSignal), undefined, undefined);
  }

  await openFile(question, "Body file", absolute);
  await openFile(question, "title file", relative);
  await openFile(question, "Option file", home);

  const history = screen.getByRole("region", { name: "Question history" });
  await openFile(history, "title file", relative);
  fireEvent.click(within(history).getByRole("button", { name: "Options (1)" }));
  await openFile(history, "option file", home);
});

it.each([false, true])("counts only unshown active descendants in the sidebar and dock (unshown work: %s)", (unshownWork) => {
  const root = "0190a000-0000-7000-8000-000000000101";
  const hidden = "0190a000-0000-7000-8000-000000000103";
  const ownHelper = {
    source: "harness", external_id: "worker-1", label: "Harness helper", parent_id: hidden,
    status: "running", harness: "claude_code", node: "fixture-node", display_to_user: false,
    active_shells_count: 0, active_schedules_count: 0, working: true,
  } as const;
  const worker = {
    source: "platform", agent: hidden, alias: "103", label: "Unshown Worker", status: "idling",
    harness: "claude_code", node: "fixture-node", display_to_user: false, active: true,
    active_shells_count: 0, active_schedules_count: 0, active_descendants_count: 2,
  } as const;
  const row = {
    agent: root, alias: "101", node: "fixture-node", harness: "claude_code", active: true,
    active_descendants_count: unshownWork ? 3 : 1,
    descendants: unshownWork ? [worker, ownHelper] : undefined,
  } satisfies LiveConversationLink;
  const child = {
    agent: "0190a000-0000-7000-8000-000000000102", alias: "102", label: "Visible child",
    parent: { agent: root }, active: true, active_schedules_count: 1,
  } as const;

  wrap(<HomePageView {...homePageProps()} AgentSidebar={AgentSidebar} selectedAddress={101}
    liveAgents={[row, child]} continuation={makeContinuation({ address: 101, agent: root, inspector: row })} />);

  expect(screen.getByRole("button", { name: "1 active schedule" })).toBeTruthy();
  if (!unshownWork) {
    expect(screen.queryByRole("button", { name: /active descendant/ })).toBeNull();
    expect(screen.queryByRole("tab", { name: /active descendant/ })).toBeNull();
    return;
  }

  const name = "2 active descendants";
  expect(screen.getByRole("button", { name })).toBeTruthy();
  const tab = screen.getByRole("tab", { name });
  fireEvent.click(tab);
  const tree = within(screen.getByTestId("descendant-tree"));
  expect(tree.getAllByRole("listitem")).toHaveLength(2);
  expect(tree.queryByText(/Visible child/)).toBeNull();
  const workerRow = tree.getByText("#103 · Unshown Worker").closest("li")!;
  expect(within(workerRow).getByText("Harness helper")).toBeTruthy();
  expect(within(workerRow).queryByRole("button", { name: /active descendant/ })).toBeNull();
});

// meiva:note
// The home address and the New Agent view, end to end: the real sidebar, the real selection hook
// and the real store, on a fake page whose address and history the test reads. The New Agent form
// is a stand-in that creates one agent on click; its own behavior is covered beside it.
// meiva:link ui/web/src/docs/frontend-state/navigation-history.md
describe("New Agent address", () => {
  const PREVIOUS_AGENT = "0190a000-0000-7000-8000-00000045a180";
  const CREATED_AGENT = "0190a000-0000-7000-8000-00000045a143";
  const ROSTER = [
    { agent: PREVIOUS_AGENT, alias: "9002", label: "Previous", node: "local", harness: "claude_code" },
    { agent: "0190a000-0000-7000-8000-00000045a142", alias: "42", label: "Other", node: "local", harness: "claude_code" },
  ] as const satisfies readonly LiveConversationLink[];
  const DESKTOP_MEDIA = {
    [`(min-width: ${BREAKPOINT_MD_PX}px)`]: true,
    [`(min-width: ${BREAKPOINT_LG_PX}px)`]: true,
  };

  function NewAgentStandIn({ onCreated }: ComponentProps<typeof NewAgentView>) {
    return (
      <section aria-label="New Agent">
        <button type="button" onClick={() => void onCreated({
          agent: CREATED_AGENT, alias: 43, node: "local", harness: "claude_code", model: "model",
        })}>{"Create"}</button>
      </section>
    );
  }

  function AddressedHome() {
    useConversationSelection(ROSTER);
    const activeId = useStore((state) => state.activeId);
    const creatingAgent = useStore((state) => state.creatingAgent);
    const setActiveId = useStore((state) => state.setActiveId);
    const props = homePageProps();
    return (
      <HomePageView {...props} store={{ ...props.store, creatingAgent, setActiveId }}
        AgentSidebar={AgentSidebar} NewAgentView={NewAgentStandIn}
        liveAgents={ROSTER} selectedAddress={activeId} />
    );
  }

  function renderHome(href: string, local: Record<string, string> = {}) {
    const browser = fakeBrowser({ href, local, media: DESKTOP_MEDIA });
    wrap(<BrowserProvider browser={browser}><AddressedHome /></BrowserProvider>);
    return browser;
  }

  function search(href: string): string {
    return new URL(href).search;
  }

  beforeEach(() => {
    useStore.setState({ activeId: null, creatingAgent: false, mobileSidebarOpen: false, searchQuery: "" });
  });

  it("opens New Agent on a reload of ?new=1 instead of the remembered or first agent", () => {
    const browser = renderHome("/?new=1", { "meiva.active.agent_id": "9002" });

    expect(screen.getByRole("region", { name: "New Agent" })).toBeTruthy();
    expect(useStore.getState()).toMatchObject({ activeId: null, creatingAgent: true });
    expect(search(browser.href())).toBe("?new=1");
    expect(browser.actions.pushed).toEqual([]);
    expect(browser.actions.replaced).toEqual([]);
  });

  it("pushes the agent's address when New Agent is left by selecting or creating an agent", async () => {
    const browser = renderHome("/?new=1");

    fireEvent.click(screen.getByRole("button", { name: "#42 · Other" }));
    expect(screen.queryByRole("region", { name: "New Agent" })).toBeNull();
    expect(useStore.getState()).toMatchObject({ activeId: 42, creatingAgent: false });
    expect(search(browser.href())).toBe("?agent_id=42");

    fireEvent.click(screen.getByTestId("sidebar-create"));
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Create" }));
      await Promise.resolve();
    });
    expect(screen.queryByRole("region", { name: "New Agent" })).toBeNull();
    expect(useStore.getState()).toMatchObject({ activeId: CREATED_AGENT, creatingAgent: false });
    expect(browser.actions.pushed.map(({ url }) => search(url))).toEqual([
      "?agent_id=42", "?new=1", `?agent_id=${CREATED_AGENT}`,
    ]);
    expect(browser.actions.replaced).toEqual([]);
  });

  it("moves between an agent and New Agent on Back and Forward without adding entries", () => {
    const browser = renderHome("/?agent_id=9002");
    fireEvent.click(screen.getByTestId("sidebar-create"));
    expect(browser.actions.pushed).toHaveLength(1);

    act(() => browser.traverse("/?agent_id=9002"));
    expect(screen.queryByRole("region", { name: "New Agent" })).toBeNull();
    expect(useStore.getState()).toMatchObject({ activeId: 9002, creatingAgent: false });
    expect(search(browser.href())).toBe("?agent_id=9002");

    act(() => browser.traverse("/?new=1"));
    expect(screen.getByRole("region", { name: "New Agent" })).toBeTruthy();
    expect(useStore.getState()).toMatchObject({ activeId: null, creatingAgent: true });
    expect(search(browser.href())).toBe("?new=1");

    expect(browser.actions.pushed).toHaveLength(1);
    expect(browser.actions.replaced).toEqual([]);
  });

  it("closes the mobile drawer when Back or Forward changes the view beneath it", () => {
    const browser = renderHome("/?agent_id=9002");
    fireEvent.click(screen.getByTestId("sidebar-create"));

    for (const address of ["/?agent_id=9002", "/?new=1"]) {
      act(() => useStore.getState().setMobileSidebarOpen(true));
      act(() => browser.traverse(address));
      expect(useStore.getState().mobileSidebarOpen).toBe(false);
    }

    act(() => useStore.getState().setMobileSidebarOpen(true));
    act(() => browser.traverse("/?new=1"));
    expect(useStore.getState().mobileSidebarOpen).toBe(true);
  });
});

describe("Sidebar activity icons", () => {
  const roster = [
    {
      agent: "0190a000-0000-7000-8000-00000045a101", alias: "101", label: "Alpha",
      node: "fixture-node", harness: "claude_code", active: true, working: false, liveness: "active",
    },
    {
      agent: "0190a000-0000-7000-8000-00000045a102", alias: "202", label: "Beta",
      node: "fixture-node", harness: "codex",
      shells: [{
        task_id: "harness:test-shell", kind: "shell", source: "harness", harness: "codex",
        status: "running", label: "pnpm dev", inspectable: false,
      }],
      active_schedules: [{
        id: 7, external_id: null, source: "platform", name: "Heartbeat check", status: "scheduled",
        trigger_kind: "every", interval_seconds: 600, cron_expr: null, run_at: null,
        timezone: null, next_launch_at: "2026-12-26T07:10:00Z",
      }],
      descendants: [{
        source: "harness", external_id: "worker-b", label: "Helper worker", status: "running",
        harness: "claude_code", node: "fixture-node", display_to_user: false, working: true,
        active_shells_count: 0, active_schedules_count: 0, active_descendants_count: 0,
      }],
    },
  ] as const satisfies readonly LiveConversationLink[];

  function DockConnectedHome() {
    useConversationSelection(roster);
    const activeId = useStore((state) => state.activeId);
    const setActiveId = useStore((state) => state.setActiveId);
    const setMobileSidebarOpen = useStore((state) => state.setMobileSidebarOpen);
    const selectAgent = useCallback((agent: AgentUuid) => {
      setActiveId(agent);
      setMobileSidebarOpen(false);
    }, [setActiveId, setMobileSidebarOpen]);
    const props = homePageProps();
    const row = roster.find((agent) => Number(agent.alias) === activeId || agent.agent === activeId);
    const continuation = row && makeContinuation({
      agent: row.agent, address: Number(row.alias), label: row.label, inspector: row,
    });
    return (
      <HomePageView {...props} store={{ ...props.store, setActiveId, selectAgent }}
        AgentSidebar={AgentSidebar} liveAgents={roster} selectedAddress={activeId} continuation={continuation} />
    );
  }

  function renderAgent(alias: number) {
    useStore.setState({ activeId: null, creatingAgent: false, mobileSidebarOpen: false, searchQuery: "" });
    const browser = fakeBrowser({ href: `/?agent_id=${alias}`, media: {
      [`(min-width: ${BREAKPOINT_MD_PX}px)`]: true,
      [`(min-width: ${BREAKPOINT_LG_PX}px)`]: true,
    } });
    wrap(<BrowserProvider browser={browser}><DockConnectedHome /></BrowserProvider>);
    expect(useStore.getState().activeId).toBe(alias);
    return browser;
  }

  function testDockSection(section: string, name: string, content: string) {
    describe(section, () => {
      function openFromSidebar() {
        fireEvent.click(screen.getByRole("button", { name }));
        expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("open");
        expect(screen.getByTestId(`dock-tab-${section}`).getAttribute("aria-selected")).toBe("true");
        expect(within(screen.getByTestId(`dock-panel-${section}`)).getByText(content)).toBeTruthy();
      }

      it("selects another agent and opens the matching panel", () => {
        const browser = renderAgent(101);
        expect(screen.queryByTestId("composer-dock")).toBeNull();
        openFromSidebar();
        expect(useStore.getState().activeId).toBe(202);
        expect(new URL(browser.href()).search).toBe("?agent_id=202");
      });

      it("opens the selected agent's collapsed dock, including after manual collapse", () => {
        renderAgent(202);
        expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
        openFromSidebar();
        fireEvent.click(screen.getByTestId("composer-dock-toggle"));
        expect(screen.getByTestId("composer-dock").getAttribute("data-composer-dock")).toBe("closed");
        openFromSidebar();
      });
    });
  }

  testDockSection("shells", "1 running shell", "pnpm dev");
  testDockSection("descendants", "1 active descendant", "Helper worker");
  testDockSection("schedules", "1 active schedule", "Heartbeat check");
});
