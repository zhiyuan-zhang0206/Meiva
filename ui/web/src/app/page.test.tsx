// meiva:note
// HomePage tests — the surface renders from its props, so a test steers the
// values it wants through `hooksState` and watches the stand-ins `page-test-mock.tsx`
// supplies (send asks the timeline to stay with a follower, handleSend errors
// bubble to toast, composerMode tri-state). No module is replaced.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
import { act, fireEvent, screen } from "@testing-library/react";
import { useState, type ComponentProps } from "react";
import { ApiProvider, useLiveChatView, type LiveContinuationView } from "@/lib/transport/transport-context";
import { createHostApi } from "@/lib/transport/host/api";
import type { HttpTransport } from "@/lib/transport/transport";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { AgentSidebar } from "@/components/agent-sidebar";
import type { NewAgentView } from "@/components/new-agent";
import { useConversationSelection } from "@/lib/agents/use-conversation-selection";
import { BrowserProvider } from "@/lib/browser/browser-provider";
import type { LiveConversationLink } from "@/lib/contracts/types";
import { BREAKPOINT_LG_PX, BREAKPOINT_MD_PX, BREAKPOINT_WIDE_PX } from "@/lib/layout/breakpoint";
import { fakeBrowser } from "@/test-support/browser";
import { Composer } from "@/components/conversation/composer";
import { HeaderBar } from "@/components/shell/header-bar";
import { useWorkspaceFileStore } from "@/lib/context/workspace-file-store";
import { useStore } from "@/lib/state/store";
import { cleanupHomePageTest, HomePageBound as HomePage, homePageProps, HomePageView, hooksState, makeContinuation, makeItem, resetHomePageTestState, wrap } from "./page-test-mock";
import { LiveChat } from "./live-conversation";

afterEach(cleanupHomePageTest);
beforeEach(resetHomePageTestState);

function liveRosterApi(roster: () => Promise<Response>, respond?: HttpTransport["fetch"]) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, options) => {
    if (path === "/api/auth/check") return Promise.resolve(Response.json({ authenticated: true }));
    if (path === "/api/chat/live/agents" || path.startsWith("/api/chat/live/agents?")) return roster();
    if (respond) return respond(path, options);
    throw new Error(`Unexpected live Chat request: ${path}`);
  });
  return createHostApi({ fetch }, vi.fn(), () => "http://localhost:3000");
}

it("reloads the roster on its normal polling interval after failure", async () => {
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
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(roster).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText("This conversation is unavailable.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(roster).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it("keeps a remote conversation through an outage and closes it once its Host answers without it", async () => {
  const row = {
    agent: "0190a000-0000-7000-8000-00000045a121", alias: "305", node: "main-mini",
    harness: "claude_code", capabilities: { stop: true },
  };
  const roster = vi.fn<() => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ agents: [row], unavailable_hosts: [] }))
    .mockResolvedValueOnce(Response.json({}, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ agents: [], unavailable_hosts: ["main-mini"] }))
    .mockResolvedValueOnce(Response.json({ agents: [row], unavailable_hosts: [] }))
    .mockResolvedValueOnce(Response.json({ agents: [], unavailable_hosts: [] }));
  const opened = vi.fn();
  const closed = vi.fn();
  const api = liveRosterApi(roster, (path, { signal }) => {
    if (path.includes("/stream")) {
      opened();
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          signal?.addEventListener("abort", () => {
            closed();
            controller.close();
          }, { once: true });
        },
      });
      return Promise.resolve(new Response(body, { headers: { "content-type": "text/event-stream" } }));
    }
    if (path.includes("/timeline?")) return Promise.resolve(Response.json({ head_seq: "0", head_rev: "0", items: [], next_before_seq: null, next_after_seq: null, active_turn_id: null, run_status: "idle", server_now: "2026-12-21T00:00:00Z" }));
    if (path.endsWith("/questions")) return Promise.resolve(Response.json({ open: [] }));
    if (path.endsWith("/steps")) return Promise.resolve(Response.json({ goal: null, steps: [], updated_at: null, max_visible_items: 6 }));
    return Promise.resolve(new Response(null, { status: 403 }));
  });
  await api.checkAuth();
  const previousSelection = useStore.getState().activeId;
  useStore.getState().setActiveId(305);

  function Draft() {
    return <input aria-label="Draft" />;
  }
  function SelectedChat() {
    const live = useLiveChatView();
    const continuation = live?.continuation;
    return <>
      <output aria-label="Roster">{live?.agents.map((agent) => agent.alias).join(",")}</output>
      <output aria-label="Conversation">{continuation?.available ? continuation.label : ""}</output>
      <HomePageView {...homePageProps()} selectedAddress={305}
        continuation={continuation && { ...continuation, answerQuestions: undefined }}
        liveRoster={live ?? undefined} Composer={Draft} />
    </>;
  }

  vi.useFakeTimers();
  try {
    wrap(<ApiProvider api={api}>
      <LiveChat client={api.liveChat}><SelectedChat /></LiveChat>
    </ApiProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(screen.getByLabelText("Roster").textContent).toBe("305");
    expect(screen.getByLabelText("Conversation").textContent).toBe("Agent #305");
    const draft = screen.getByRole<HTMLInputElement>("textbox", { name: "Draft" });
    fireEvent.change(draft, { target: { value: "A draft" } });

    expect(opened).toHaveBeenCalledOnce();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    const kept = () => {
      expect(screen.getByLabelText("Roster").textContent).toBe("305");
      expect(screen.getByLabelText("Conversation").textContent).toBe("Agent #305");
      expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
      expect(closed).not.toHaveBeenCalled();
    };
    expect(screen.getByText("Could not load live conversations.")).toBeTruthy();
    kept();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText("Unavailable hosts: main-mini")).toBeTruthy();
    kept();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    kept();
    expect(opened).toHaveBeenCalledOnce();
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(screen.getByText("This conversation is unavailable.")).toBeTruthy();
    expect(screen.getByLabelText("Roster").textContent).toBe("");
    expect(screen.getByLabelText("Conversation").textContent).toBe("");
    expect(closed).toHaveBeenCalledOnce();
    expect(useStore.getState().activeId).toBe(305);
  } finally {
    useStore.getState().setActiveId(previousSelection);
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
    await act(async () => { await vi.advanceTimersByTimeAsync(2_000 + 4_000); });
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

it("opens a reply file from Inspector and remembers it when toggling Inspector", async () => {
  const agent = "0190a000-0000-7000-8000-00000045a121";
  const openWorkspaceFile = vi.fn();
  const continuation: LiveContinuationView = {
    agent, address: agent, label: "Fixture",
    inspector: { node: "fixture-node", harness: "claude_code" },
    workspace: {
      list: () => Promise.resolve({
        path: "",
        root: { kind: "workspace", path: "", agent_id: null },
        parent: null,
        truncated: false,
        entries: [],
      }),
      url: vi.fn(),
      content: () => Promise.resolve({
        root: { kind: "machine", path: "/", agent_id: null },
        path: "/tmp/report.md", name: "report.md", extension: ".md", content: "# Open report",
        size: 13, binary: false, modified_at: "2026-12-13T00:00:00Z",
      }),
    },
    openWorkspaceFile,
    readDocument: () => Promise.resolve({ content: null, modified_at: null }),
    available: true, loading: false, items: [], hasActiveWork: false, canSend: false, canStop: false,
    hasMoreOlder: false, loadingOlder: false, readerLoadingOlder: false, loadOlder: vi.fn(),
    submit: () => Promise.resolve(false), stop: vi.fn(),
  };
  function Fixture() {
    const [workspaceFile, select] = useState<LiveContinuationView["workspaceFile"]>();
    return (
      <>
        <button type="button" onClick={() => select({ path: "file:///tmp/report.md", sourceItemId: "fixture-reply" })}>Select reply file</button>
        <HomePageView {...homePageProps()} contextPanel={{ open: true, setOpen: vi.fn() }}
          selectedAddress={agent} continuation={{ ...continuation, workspaceFile }} />
      </>
    );
  }
  wrap(<Fixture />);
  fireEvent.click(screen.getByRole("button", { name: "Open inspector" }));
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Select reply file" }));
  expect(await screen.findByRole("heading", { name: "Open report" })).toBeTruthy();
  expect(screen.queryByTestId("shared-inspector")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Open inspector" }));
  expect(await screen.findByTestId("shared-inspector")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Close inspector" }));
  expect(await screen.findByRole("heading", { name: "Open report" })).toBeTruthy();
  expect(openWorkspaceFile).not.toHaveBeenCalled();
});

describe("HomePage top-level render", () => {
  it("no selection → composer 'disabled' + label '…'", () => {
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("disabled");
    expect(screen.getByTestId("header-bar").getAttribute("data-label")).toBe("…");
  });
  it("names the resumed conversation in the bar and keeps the label while Inspector mode is on", () => {
    // meiva:note
    // Inspector changes what the right column shows, not which conversation the
    // reader is in: a bar titled "Inspector" made the agent behind it disappear.
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    const continuation = makeContinuation({ label: "Agent #305 · research", inspector: { node: "fixture-node", harness: "claude_code" } });
    wrap(<HomePage selectedAddress={305} continuation={continuation} contextPanel={{ open: true, setOpen: vi.fn() }} />);
    const label = screen.getByTestId("header-bar").getAttribute("data-label");
    expect(label).toBe("Agent #305 · research");
    expect(label).not.toContain("Inspector");
  });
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
  it("offers the first-message composer for an empty conversation", () => {
    wrap(<HomePage selectedAddress={305} continuation={makeContinuation()} Composer={Composer} />);
    expect(screen.getByPlaceholderText("Send the first message")).toBeTruthy();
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
    // Timeline renders inside the surface, not in a capped column.
    expect(surface.contains(screen.getByTestId("timeline"))).toBe(true);
    // Timeline content column: capped + centered inside the scroll viewport.
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("800px");
    // Floating bars sit on top of the surface as direct children (their
    // absolute + backdrop-blur classes are asserted in header-bar.test.tsx).
    const header = screen.getByTestId("header-bar");
    expect(header.parentElement).toBe(surface);
    const composer = screen.getByTestId("composer");
    expect(surface.contains(composer)).toBe(true);
  });

  // The timeline-surface classes are the raw material of no page scroll, a surface no
  // wider than its parent, a composer that fits and a single scroll region, which the
  // real-engine layer (tests/e2e/visual/test_layout_invariants.py) measures.
  it("keeps the timeline surface's layout contract classes", () => {
    // The contract classes are the six primitives — the surface carries all of them.
    wrap(<HomePage />);
    const surface = screen.getByTestId("timeline-surface");
    const classes = surface.className.split(" ");
    for (const c of [FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0]) {
      expect(classes).toContain(c);
    }
  });

  it("narrow viewport → content column full-width (no maxWidth)", () => {
    hooksState.isDesktop = false;
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("");
    expect(screen.getByTestId("composer").getAttribute("data-max-width")).toBe("undefined");
    expect(screen.getByTestId("header-bar").parentElement).toBe(
      screen.getByTestId("timeline-surface"),
    );
  });
  it("desktop viewport → content column keeps the pixel cap", () => {
    hooksState.isDesktop = true;
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("800px");
    expect(screen.getByTestId("composer").getAttribute("data-max-width")).toBe("800px");
  });

  // meiva:note
  // Desktop is a side panel and mobile is a
  // full-screen overlay. The panel is mounted when its own open state is true.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  it("starts with the mobile right panel closed", () => {
    hooksState.isLarge = false;
    const continuation = makeContinuation({ inspector: { node: "fixture-node", harness: "claude_code" } });
    wrap(<HomePage selectedAddress={305} continuation={continuation} />);
    expect(screen.queryByRole("complementary", { name: "To user" })).toBeNull();
  });
  it("renders an open context panel beside HomeContent in the desktop resizable group", () => {
    const setOpen = vi.fn();
    const continuation = makeContinuation({ inspector: { node: "fixture-node", harness: "claude_code" } });
    wrap(<HomePage selectedAddress={305} continuation={continuation} contextPanel={{ open: true, setOpen }} />);

    // v4 nests each Panel: the group's direct child is the sizing node
    // ([data-panel]); the element that carries the panel's className wraps the
    // content inside it.
    const main = screen.getByRole("main");
    const homeContent = screen.getByTestId("timeline-surface").closest("section");
    const panel = screen.getByRole("complementary", { name: "To user" }).closest("[data-panel]");
    const timelineGroup = homeContent?.closest('[data-slot="resizable-panel-group"]');
    expect(timelineGroup).toBeTruthy();
    expect(main.contains(timelineGroup!)).toBe(true);
    expect(panel?.parentElement).toBe(timelineGroup);
    expect(panel?.previousElementSibling?.getAttribute("role")).toBe("separator");
    expect(screen.queryByTestId("header-pinned-right")).toBeNull();
  });
  it("offers the reopen control at the bar's right edge while the desktop panel is closed", () => {
    const setOpen = vi.fn();
    const continuation = makeContinuation({ inspector: { node: "fixture-node", harness: "claude_code" } });
    wrap(<HomePage selectedAddress={305} continuation={continuation} contextPanel={{ open: false, setOpen }} />);
    const pinned = screen.getByTestId("header-pinned-right");
    fireEvent.click(pinned.querySelector("button")!);
    expect(setOpen).toHaveBeenCalledWith(true);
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

it("shows external agent label without header badges and passes display_to_user suggestions in HomePageView", () => {
  const externalUuid = "0190a000-0000-7000-8000-000000009001";
  const api = liveRosterApi(() => Promise.resolve(Response.json({ agents: [], unavailable_hosts: [] })));
  const props = homePageProps();
  const continuation: LiveContinuationView = {
    address: 9001,
    agent: externalUuid,
    label: "Agent #9001 · Architect",
    available: true,
    loading: false,
    items: [makeItem({ item_id: "1", kind: "assistant_message", payload: "Ready for review", reply_mode: "naive" })],
    hasActiveWork: false,
    canSend: true,
    canStop: false,
    hasMoreOlder: false,
    loadingOlder: false,
    readerLoadingOlder: false,
    loadOlder: vi.fn(),
    submit: vi.fn().mockResolvedValue(true),
    stop: vi.fn(),
    readDocument: vi.fn(),
    suggestions: ["Approve", "Request changes"],
  };
  wrap(
    <ApiProvider api={api}>
      <HomePageView
        {...props}
        selectedAddress={9001}
        continuation={continuation}
      />
    </ApiProvider>,
  );
  expect(screen.getByTestId("header-bar").getAttribute("data-label")).toBe("Agent #9001 · Architect");
  expect(screen.queryByTestId("header-external-badge")).toBeNull();
  expect(screen.queryByTestId("header-external-host")).toBeNull();
  expect(screen.queryByTestId("header-external-status")).toBeNull();
  expect(screen.getByTestId("composer").getAttribute("data-suggestion")).toBe("Approve|Request changes");
});

function renderStepsHome(pending: boolean) {
  const api = liveRosterApi(() => Promise.resolve(Response.json({ agents: [], unavailable_hosts: [] })));
  const props = homePageProps();
  const continuation: LiveContinuationView = {
    address: 305,
    agent: "0190a000-0000-7000-8000-000000000305",
    label: "Agent #305",
    available: true,
    loading: false,
    items: [],
    hasActiveWork: true,
    canSend: true,
    canStop: true,
    hasMoreOlder: false,
    loadingOlder: false,
    readerLoadingOlder: false,
    loadOlder: vi.fn(),
    submit: vi.fn().mockResolvedValue(true),
    stop: vi.fn(),
    readDocument: vi.fn(),
    pendingMessages: pending
      ? [{ id: 1, source: "user", sender: "user", content: "queued while working", images: null }]
      : [],
    steps: {
      goal: "Build and verify the UI",
      steps: [
        { title: "Build UI", status: "done", status_changed_at: "2026-12-15T09:00:00Z" },
        { title: "Verify tests", status: "in_progress", status_changed_at: "2026-12-15T09:01:00Z" },
      ],
      updated_at: "2026-12-15T09:01:00Z",
      max_visible_items: 6,
    },
  };
  wrap(
    <ApiProvider api={api}>
      <HomePageView {...props} selectedAddress={305} continuation={continuation} />
    </ApiProvider>,
  );
}

const follows = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

it("renders the unified composer dock above the composer in HomePageView when continuation.steps has items", () => {
  renderStepsHome(false);
  expect(screen.getByTestId("dock-tab-steps").textContent).toBe("Steps1/2");
  expect(follows(screen.getByTestId("composer-dock"), screen.getByTestId("composer"))).toBe(true);
});

it("places the unified dock above TimelineView stacking context and keeps Pending inside the same dock slot", () => {
  renderStepsHome(true);
  const timeline = screen.getByTestId("timeline");
  const dock = screen.getByTestId("composer-dock");
  const composer = screen.getByTestId("composer");
  const slot = screen.getByTestId("composer-dock-slot");
  const bottomDock = screen.getByTestId("composer-bottom-dock");
  const surface = screen.getByTestId("timeline-surface");

  expect(follows(timeline, dock)).toBe(true);
  expect(follows(dock, composer)).toBe(true);
  expect(screen.queryByTestId("agent-steps-slot")).toBeNull();
  expect(bottomDock.contains(dock)).toBe(true);
  expect(slot.parentElement).toBe(surface);
  // composer-dock-slot must sit above sibling ScrollToBottomButton (z-20) to prevent click interception.
  expect(slot.className).toContain("z-30");
  expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();
  expect(screen.getByTestId("dock-tab-pending")).toBeTruthy();
});

it("renders no composer dock bar when an agent has no active dock items", () => {
  const props = homePageProps();
  const continuation = makeContinuation();
  wrap(<HomePageView {...props} selectedAddress={305} continuation={continuation} />);
  expect(screen.queryByTestId("composer-dock")).toBeNull();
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
      shells: [{
        task_id: "shell-1",
        kind: "shell",
        source: "platform",
        status: "running",
        label: "dev server",
        inspectable: true,
      }],
      subagents: [{
        source: "harness",
        external_id: "worker-1",
        label: "Worker",
        status: "running",
        harness: "claude_code",
        node: "fixture-node",
        display_to_user: true,
        active_shells_count: 0,
        active_schedules_count: 0,
        active_workers_count: 0,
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
  expect(screen.getByTestId("dock-tab-running")).toBeTruthy();

  view.rerender(<HomePageView {...props} selectedAddress={202} continuation={agentBBase} />);
  expect(screen.getAllByTestId("composer-dock")).toHaveLength(1);
  expect(screen.queryByTestId("dock-tab-running")).toBeNull();
  expect(screen.getByTestId("dock-tab-steps")).toBeTruthy();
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
    [`(min-width: ${BREAKPOINT_WIDE_PX}px)`]: true,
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

  it("drops the previous agent_id and pushes ?new=1 when the sidebar + opens New Agent", () => {
    const browser = renderHome("/?agent_id=9002");
    expect(useStore.getState().activeId).toBe(9002);

    fireEvent.click(screen.getByTestId("sidebar-create"));

    expect(screen.getByRole("region", { name: "New Agent" })).toBeTruthy();
    expect(useStore.getState()).toMatchObject({ activeId: null, creatingAgent: true });
    expect(search(browser.href())).toBe("?new=1");
    expect(browser.actions.pushed.map(({ url }) => search(url))).toEqual(["?new=1"]);
    expect(browser.local.read("meiva.active.agent_id")).toEqual({ state: "absent" });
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
});
