// meiva:note
// HomePage tests — the surface renders from its props, so a test steers the
// values it wants through `hooksState` and watches the stand-ins `page-test-mock.tsx`
// supplies (send asks the timeline to stay with a follower, handleSend errors
// bubble to toast, composerMode tri-state). No module is replaced.
// meiva:link ui/web/src/docs/frontend-state/frontend-state.md
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen } from "@testing-library/react";
import { useState } from "react";
import { ApiProvider, useLiveChatView, WallClockProvider, type LiveContinuationView } from "@/lib/transport/transport-context";
import { createFrozenChatApi } from "@/lib/transport/frozen-chat/api";
import type { HttpTransport } from "@/lib/transport/transport";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { FLEX, FLEX_1, FLEX_COL, MIN_H_0, MIN_W_0 } from "@/lib/layout/layout";
import { LAYOUT_INVARIANTS, LAYOUT_VIEWPORT_TIERS } from "@/lib/layout/layout";
import { transport } from "@/test-support/fake-api";
import { deferred } from "@/test-support/deferred";
import { useStore } from "@/lib/state/store";
import { cleanupHomePageTest, HomePageBound as HomePage, homePageProps, HomePageView, hooksState, inspectorMockState, makeAgent, makeItem, resetHomePageTestState, setReplySuggestions, setPendingQuestions, wrap } from "./page-test-mock";
import { LiveChat } from "./live-conversation";

afterEach(cleanupHomePageTest);
beforeEach(resetHomePageTestState);

function liveRosterApi(roster: () => Promise<Response>, respond?: HttpTransport["fetch"]) {
  const fetch = vi.fn<HttpTransport["fetch"]>((path, options) => {
    if (path === "/api/auth/check") return Promise.resolve(Response.json({ authenticated: true }));
    if (path === "/api/chat/live/agents") return roster();
    if (respond) return respond(path, options);
    throw new Error(`Unexpected live Chat request: ${path}`);
  });
  return createFrozenChatApi({
    fetch, openUpload: vi.fn(), now: () => 0,
    keys: { randomUUID: () => "fixture", getRandomValues: (data) => data },
  }, vi.fn(), () => "http://localhost:3000");
}

it("automatically backs off and reloads the first live roster", async () => {
  const roster = vi.fn<() => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ detail: "Roster unavailable" }, { status: 503 }))
    .mockRejectedValueOnce(new TypeError("Network connection lost"))
    .mockResolvedValueOnce(Response.json({ agents: [] }));
  const api = liveRosterApi(roster);
  await expect(api.checkAuth()).resolves.toEqual({ authenticated: true });

  function SelectedChat() {
    const live = useLiveChatView();
    const props = homePageProps();
    return <HomePageView {...props} agents={{ ...props.agents, activeId: null, activeAgent: undefined }}
      selectedAddress={405} liveRoster={live ?? undefined} />;
  }
  vi.useFakeTimers();
  try {
    wrap(<ApiProvider api={api} frozenChat>
      <LiveChat client={api.liveChat} getJournal={() => null}><SelectedChat /></LiveChat>
    </ApiProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(500); });
    expect(screen.getByText("Could not load live conversations.")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
    expect(roster).toHaveBeenCalledTimes(1);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(roster).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(roster).toHaveBeenCalledTimes(2);
    await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
    expect(screen.getByText("This conversation is unavailable.")).toBeTruthy();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(roster).toHaveBeenCalledTimes(3);
  } finally {
    vi.useRealTimers();
  }
});

it.each([200, 403])("keeps Chat mounted during roster outages until a definitive %i", async (status) => {
  const row = {
    agent: "018f4a49-52fd-7afd-8291-c1e0ec45a121", alias: "405", node: "macmini",
    generation: 3, harness: "claude_code", capabilities: { submit: true, stop: true },
  };
  const roster = vi.fn<() => Promise<Response>>()
    .mockResolvedValueOnce(Response.json({ agents: [row] }))
    .mockResolvedValueOnce(Response.json({}, { status: 503 }))
    .mockResolvedValueOnce(Response.json({ agents: [], incomplete_nodes: ["macmini"] }))
    .mockResolvedValueOnce(Response.json({ agents: [] }, { status }));
  const opened = vi.fn();
  const closed = vi.fn();
  const api = liveRosterApi(roster, (path, { signal }) => {
    if (path.includes("/stream?")) {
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
    if (path.includes("/timeline?")) return Promise.resolve(Response.json({ entries: [], next_before_id: null }));
    if (path.includes("/questions?")) return Promise.resolve(Response.json({ questions: [] }));
    return Promise.resolve(new Response(null, { status: 403 }));
  });
  await api.checkAuth();
  const previousSelection = useStore.getState().activeId;
  useStore.getState().setActiveId(405);

  function Draft() {
    return <input aria-label="Draft" />;
  }
  function SelectedChat() {
    const live = useLiveChatView();
    const continuation = live?.continuation;
    return <>
      <output aria-label="Roster">{live?.agents.map((agent) => agent.alias).join(",")}</output>
      <output aria-label="Conversation">{continuation?.available ? continuation.label : ""}</output>
      <HomePageView {...homePageProps()} selectedAddress={405}
        continuation={continuation && { ...continuation, answerQuestions: undefined }}
        liveRoster={live ?? undefined} Composer={Draft} />
    </>;
  }

  vi.useFakeTimers();
  try {
    wrap(<ApiProvider api={api} frozenChat>
      <LiveChat client={api.liveChat} getJournal={() => null}><SelectedChat /></LiveChat>
    </ApiProvider>);
    await act(async () => { await vi.advanceTimersByTimeAsync(50); });
    expect(screen.getByLabelText("Roster").textContent).toBe("405");
    expect(screen.getByLabelText("Conversation").textContent).toBe("Agent #405");
    const draft = screen.getByRole<HTMLInputElement>("textbox", { name: "Draft" });
    fireEvent.change(draft, { target: { value: "A draft" } });

    expect(opened).toHaveBeenCalledOnce();
    for (const [elapsed, calls] of [[5_000, 2], [1_000, 3]]) {
      await act(async () => { await vi.advanceTimersByTimeAsync(elapsed); });
      expect(roster).toHaveBeenCalledTimes(calls);
      expect(screen.getByLabelText("Roster").textContent).toBe("405");
      expect(screen.getByLabelText("Conversation").textContent).toBe("Agent #405");
      expect(screen.getByRole("textbox", { name: "Draft" })).toBe(draft);
      expect(draft.value).toBe("A draft");
      expect(screen.queryByText("Could not load live conversations.")).toBeNull();
      expect(opened).toHaveBeenCalledOnce();
      expect(closed).not.toHaveBeenCalled();
    }

    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });
    expect(roster).toHaveBeenCalledTimes(4);
    expect(closed).toHaveBeenCalledOnce();
    expect(screen.getByLabelText("Roster").textContent).toBe("");
    expect(screen.getByLabelText("Conversation").textContent).toBe("");
    expect(screen.getByRole<HTMLInputElement>("textbox", { name: "Draft" }).value).toBe("");
  } finally {
    useStore.getState().setActiveId(previousSelection);
    vi.useRealTimers();
  }
});

it("opens a reply file from Inspector and remembers it when toggling Inspector", async () => {
  const agent = "018f4a49-52fd-7afd-8291-c1e0ec45a121";
  const openWorkspaceFile = vi.fn();
  const continuation: LiveContinuationView = {
    agent, address: agent, generation: 3, label: "Fixture",
    inspector: { node: "fixture-node", harness: "claude_code" },
    workspace: {
      list: vi.fn(), file: vi.fn(),
      content: () => Promise.resolve({
        root: { kind: "machine", path: "/", agent_id: null },
        path: "/tmp/report.md", name: "report.md", extension: ".md", content: "# Open report",
        size: 13, binary: false, modified_at: "2026-12-13T00:00:00Z",
      }),
    },
    openWorkspaceFile,
    readDocument: () => Promise.resolve({ content: null, modified_at: null }),
    available: true, loading: false, items: [], status: null, hasActiveWork: false, canSend: false, canStop: false,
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

describe("HomePage reply suggestion", () => {
  const agentSpoke = [
    makeItem({ item_id: "1.0", kind: "inbound_chat", source: "user", payload: "deploy?" }),
    makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Deploy now?" }),
  ];
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    setReplySuggestions({ suggestions: ["Yes, go ahead.", "Not yet."], reason: null });
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling" })];
    hooksState.timelineItems = agentSpoke;
    hooksState.settings = { "display.timeline_width_px": 768, "behavior.replySuggestions": true };
  });
  afterEach(() => {
    vi.useRealTimers();
  });
  // meiva:note
  // The reply is settled by hand: the debounce firing is a counted fact (`toHaveBeenCalled`),
  // and the answer lands inside `act`. No `waitFor`, so a loaded machine cannot turn this into
  // a failure, and no longer timeout can hide a regression.
  it("hands the drafted reply to the composer after the quiet period", async () => {
    const reply = deferred<{ suggestions: string[]; reason: string | null }>();
    transport.getReplySuggestion.mockImplementation(() => reply.promise);
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-suggestion")).toBe("");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1000);
    });
    // meiva:note
    // The quiet period ended and the request went out for this agent, carrying a signal.
    expect(transport.getReplySuggestion).toHaveBeenCalledTimes(1);
    expect(transport.getReplySuggestion.mock.calls[0][0]).toBe(5);
    expect(transport.getReplySuggestion.mock.calls[0][1]).toBeInstanceOf(AbortSignal);
    await act(async () => {
      reply.resolve({ suggestions: ["Yes, go ahead.", "Not yet."], reason: null });
      await Promise.resolve();
      await Promise.resolve();
    });
    expect(screen.getByTestId("composer").getAttribute("data-suggestion")).toBe("Yes, go ahead.|Not yet.");
  });
  it("uses the independent suggestion service when no publication offers suggestions", async () => {
    transport.getUserMessages.mockResolvedValue({ mode: "prefix", seen_id: 0, items: [] });
    wrap(<HomePage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(5000); });
    expect(transport.getReplySuggestion).toHaveBeenCalled();
  });
  it("never asks while the agent is running", async () => {
    hooksState.agents = [makeAgent({ agent_id: 5, status: "running" })];
    wrap(<HomePage />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(transport.getReplySuggestion).not.toHaveBeenCalled();
  });
  it("never asks while the turn signal is active", async () => {
    hooksState.turnActive = true;
    wrap(<HomePage />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(transport.getReplySuggestion).not.toHaveBeenCalled();
  });
  it("never asks when the user turned the setting off", async () => {
    hooksState.settings = { "display.timeline_width_px": 768, "behavior.replySuggestions": false };
    wrap(<HomePage />);
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5000);
    });
    expect(transport.getReplySuggestion).not.toHaveBeenCalled();
  });
});

// meiva:note
// Opening an agent in a visible page marks its deliveries seen and asks the timeline to bring the first
// delivery past the position it held on entry into view; a hidden page does neither.
// meiva:link ui/web/src/docs/frontend-components/agent-sidebar.md
describe("HomePage unseen deliveries", () => {
  const unseen = {
    id: 9, agent_id: 5, mode: "prefix" as const, source_key: "assistant:m1:0.0", content: "Done",
    suggestions: [], created_at: "2026-11-10T00:00:00Z", seen: false,
  };
  const setVisibility = (state: "visible" | "hidden") => {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: () => state });
    document.dispatchEvent(new Event("visibilitychange"));
  };
  beforeEach(() => {
    vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, agent_uuid: "0190a000-0000-7000-8000-000000000005", status: "idling", has_unread_user_messages: true })];
    hooksState.timelineItems = [makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Done", source_message_id: "m1" })];
    transport.getUserMessages
      .mockResolvedValueOnce({ mode: "prefix", seen_id: 4, items: [unseen] })
      .mockResolvedValue({ mode: "prefix", seen_id: 9, items: [unseen] });
    transport.writePublicationReadState.mockResolvedValue({ state: "applied", seen_id: 9, manual_unread_revision: null });
  });
  afterEach(() => {
    vi.useRealTimers();
    setVisibility("visible");
  });
  const settle = () => act(async () => { await vi.advanceTimersByTimeAsync(1000); });

  it("reveals the first unseen delivery and marks everything seen up to the newest fetched id", async () => {
    wrap(<HomePage />);
    await settle();
    expect(screen.getByTestId("timeline").getAttribute("data-reveal")).toBe("2.0");
    expect(transport.getUserMessages).toHaveBeenCalledWith("0190a000-0000-7000-8000-000000000005", expect.any(AbortSignal));
    expect(transport.writePublicationReadState).toHaveBeenCalledTimes(1);
    expect(transport.writePublicationReadState).toHaveBeenCalledWith("0190a000-0000-7000-8000-000000000005", { action: "advance_seen", up_to_id: 9 }, expect.any(String));
  });

  it("keeps the numeric feed and seen write for a loaded PG card", async () => {
    const props = homePageProps();
    const legacy = makeAgent({ agent_id: 5, status: "idling", has_unread_user_messages: true });
    transport.markUserMessagesSeen.mockResolvedValue({ seen_id: 9, advanced: true });
    wrap(<HomePageView {...props} agents={{ ...props.agents, agents: [legacy], activeAgent: legacy }} />);
    await settle();
    expect(transport.getUserMessages).toHaveBeenCalledWith(5, expect.any(AbortSignal));
    expect(transport.markUserMessagesSeen).toHaveBeenCalledWith(5, { up_to_id: 9 }, expect.any(String));
    expect(transport.writePublicationReadState).not.toHaveBeenCalled();
  });

  it.each([undefined, makeAgent({ agent_id: 5 })])(
    "does not read or advance a Node feed without an authorized UUID card",
    async (activeAgent) => {
      const props = homePageProps();
      wrap(<HomePageView {...props} agents={{ ...props.agents, activeAgent, nodes: {} }} />);
      await settle();
      expect(transport.getUserMessages).not.toHaveBeenCalled();
      expect(transport.markUserMessagesSeen).not.toHaveBeenCalled();
      expect(transport.writePublicationReadState).not.toHaveBeenCalled();
    },
  );

  it("does nothing while the page is hidden and acts when it returns", async () => {
    transport.getUserMessages.mockReset();
    transport.getUserMessages.mockResolvedValue({ mode: "prefix", seen_id: 4, items: [unseen] });
    transport.writePublicationReadState.mockImplementationOnce(() => {
      transport.getUserMessages.mockResolvedValue({ mode: "prefix", seen_id: 9, items: [unseen] });
      return { state: "applied", seen_id: 9, manual_unread_revision: null };
    });
    setVisibility("hidden");
    wrap(<HomePage />);
    await settle();
    expect(transport.writePublicationReadState).not.toHaveBeenCalled();
    expect(screen.getByTestId("timeline").getAttribute("data-reveal")).toBe("");
    act(() => setVisibility("visible"));
    await settle();
    expect(transport.writePublicationReadState).toHaveBeenCalledTimes(1);
    expect(transport.writePublicationReadState).toHaveBeenCalledWith("0190a000-0000-7000-8000-000000000005", { action: "advance_seen", up_to_id: 9 }, expect.any(String));
    expect(screen.getByTestId("timeline").getAttribute("data-reveal")).toBe("2.0");
  });
});

describe("HomePage top-level render", () => {
  it("keeps a cold checkpoint failure visible with manual Retry until a successful read", () => {
    hooksState.activeId = 42;
    hooksState.agents = [makeAgent({ agent_id: 42 })];
    hooksState.timelineError = new Error("Checkpoint history unavailable for agent 42");
    const view = wrap(<HomePage />);
    expect(screen.getByRole("alert").textContent).toContain("Could not load this conversation.");
    expect(screen.getByRole("alert").textContent).toContain("Checkpoint history unavailable for agent 42");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(hooksState.retryTimeline).toHaveBeenCalledOnce();
    hooksState.timelineError = null;
    hooksState.timelineItems = [makeItem({ item_id: "0.1", kind: "agent_chat", payload: "read restored" })];
    view.rerender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={new QueryClient()}><HomePage /></QueryClientProvider>
      </WallClockProvider>,
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("timeline").getAttribute("data-item-count")).toBe("1");
  });
  it("silently retains loaded history during background refresh errors without showing error banner", () => {
    hooksState.activeId = 42;
    hooksState.agents = [makeAgent({ agent_id: 42 })];
    hooksState.timelineItems = [makeItem({ item_id: "0.1", kind: "agent_chat", payload: "retained history" })];
    hooksState.timelineError = new Error("Checkpoint history unavailable for agent 42");
    hooksState.timelineFetching = true;
    wrap(<HomePage />);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByTestId("timeline").getAttribute("data-item-count")).toBe("1");
  });
  it("activeId=null → composer 'disabled' + label '…'", () => {
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("disabled");
    expect(screen.getByTestId("header-bar").getAttribute("data-label")).toBe("…");
  });
  it("activeId not null + agent in list → label contains #N + label (status moved to the inspector, task #3904)", () => {
    hooksState.activeId = 5;
    hooksState.agents = [
      makeAgent({ agent_id: 5, label: "research", status: "idling" }),
    ];
    wrap(<HomePage />);
    const label = screen.getByTestId("header-bar").getAttribute("data-label");
    expect(label).toContain("Agent #5");
    expect(label).toContain("research");
    expect(label).not.toContain("Idling");
    // meiva:note
    // The harness belongs to the inspector's Liveness section, not to the title bar:
    // naming it there was information the reader never acts on (user 2026-10-21).
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    expect(label).not.toContain("Meiva");
  });
  it("keeps the agent label while Inspector mode is on", () => {
    // meiva:note
    // Inspector changes what the right column shows, not which conversation the
    // reader is in: a bar titled "Inspector" made the agent behind it disappear
    // (user 2026-10-21).
    // meiva:link ui/web/src/docs/frontend-components/home-shell-chrome/home-shell-chrome.md
    hooksState.activeId = 5;
    hooksState.isLarge = true;
    hooksState.settings = { "display.timeline_width_px": 768 };
    hooksState.contextPanelOpen = true;
    hooksState.agents = [makeAgent({ agent_id: 5, label: "research", status: "idling" })];
    wrap(<HomePage />);
    const label = screen.getByTestId("header-bar").getAttribute("data-label");
    expect(label).toContain("Agent #5");
    expect(label).not.toContain("Inspector");
  });
  it("toast is NOT rendered by the page (the renderer moved to the root ToastHost in Providers, Task #1051)", () => {
    hooksState.toast = "Save failed: 500";
    wrap(<HomePage />);
    expect(screen.queryByText("Save failed: 500")).toBeNull();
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
    // viewport has nothing to scroll, the timeline freezes (Task #874, the
    // v0.1.30 mobile-scroll regression).
    expect(surface.className.split(" ")).toContain(FLEX);
    expect(surface.className.split(" ")).toContain(FLEX_COL);
    // min-w-0: the surface is a flex item of the page section. Without it,
    // min-width:auto resolves to the composer footer's min-content (~700px),
    // so on a mobile viewport the surface lays out wider than its
    // overflow-hidden section and the right side is clipped with no way to
    // scroll to it (Task #979 — the v0.1.39 mobile right-truncation report).
    expect(surface.className.split(" ")).toContain(MIN_W_0);
    // Timeline renders inside the surface, not in a capped column.
    expect(surface.contains(screen.getByTestId("timeline"))).toBe(true);
    // Timeline content column: capped + centered inside the scroll viewport.
    const timeline = screen.getByTestId("timeline");
    expect(timeline.style.maxWidth).toBe("768px");
    // Floating bars sit on top of the surface as direct children (their
    // absolute + backdrop-blur classes are asserted in header-bar.test.tsx).
    const header = screen.getByTestId("header-bar");
    expect(header.parentElement).toBe(surface);
    const composer = screen.getByTestId("composer");
    expect(surface.contains(composer)).toBe(true);
  });

  // R4 (Task #1024): the jsdom class-contract layer covers every timeline
  // invariant in LAYOUT_INVARIANTS (the shared checklist with the
  // Playwright layer). The timeline-surface classes asserted above are the
  // raw material of I1 (no page scroll), I2 (surface not wider than parent),
  // I3 (composer fits) and I6 (single scroll region) — this guard fails when
  // someone adds an invariant to lib/layout.ts without a jsdom contract for
  // the timeline page.
  it("jsdom contract covers every timeline invariant in LAYOUT_INVARIANTS", () => {
    const timelineInvariants = LAYOUT_INVARIANTS.filter((i) => i.pages.includes("timeline"));
    expect(timelineInvariants.map((i) => i.id).sort()).toEqual(["I1", "I2", "I3", "I6"]);
    // The contract classes are the six primitives — the surface carries all of them.
    wrap(<HomePage />);
    const surface = screen.getByTestId("timeline-surface");
    const classes = surface.className.split(" ");
    for (const c of [FLEX, FLEX_COL, FLEX_1, MIN_H_0, MIN_W_0]) {
      expect(classes).toContain(c);
    }
    // Three viewport tiers are the engine-test contract (asserted for real in
    // tests/e2e/visual/test_layout_invariants.py); keep them pinned here so the
    // shared checklist cannot drift.
    expect(LAYOUT_VIEWPORT_TIERS).toEqual([320, 390, 768]);
  });
  it("content column maxWidth follows display.timeline_width_px", () => {
    hooksState.settings = { "display.timeline_width_px": 960 };
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("960px");
  });

  it("narrow viewport → content column full-width (no maxWidth, setting ignored)", () => {
    hooksState.isDesktop = false;
    hooksState.settings = { "display.timeline_width_px": 512 };
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("");
    expect(screen.getByTestId("composer").getAttribute("data-max-width")).toBe("undefined");
    expect(screen.getByTestId("header-bar").parentElement).toBe(
      screen.getByTestId("timeline-surface"),
    );
  });
  it("desktop viewport → content column keeps the pixel cap", () => {
    hooksState.isDesktop = true;
    hooksState.settings = { "display.timeline_width_px": 960 };
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").style.maxWidth).toBe("960px");
    expect(screen.getByTestId("composer").getAttribute("data-max-width")).toBe(
      "960px",
    );
  });

  // meiva:note
  // User ruling 2026-08-23: desktop is a side panel and mobile is a
  // full-screen overlay. The panel is mounted when its own open state is true.
  // meiva:link ui/web/src/docs/frontend-state/shared-context/shared-context.md
  it("starts with the mobile right panel closed", () => {
    hooksState.isLarge = false;
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5 })];
    wrap(<HomePage />);
    expect(screen.queryByTestId("inspector-panel")).toBeNull();
    expect(hooksState.inspectorSetOpen).not.toHaveBeenCalled();
  });
  it("renders an open inspector beside HomeContent in the desktop resizable group", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5 })];
    hooksState.settings = { "display.timeline_width_px": 768 };
    hooksState.contextPanelOpen = true;
    wrap(<HomePage />);

    // v4 nests each Panel: the group's direct child is the sizing node
    // ([data-panel]); the element that carries the panel's className wraps the
    // content inside it.
    const main = screen.getByRole("main");
    const homeContent = screen.getByTestId("timeline-surface").closest("section");
    const panel = await screen.findByTestId("inspector-panel");
    const timelineGroup = homeContent?.closest('[data-slot="resizable-panel-group"]');
    const inspectorPanel = panel.closest("[data-panel]");
    expect(timelineGroup).toBeTruthy();
    expect(main.contains(timelineGroup!)).toBe(true);
    expect(inspectorPanel?.parentElement).toBe(timelineGroup);
    expect(inspectorPanel?.previousElementSibling?.getAttribute("role")).toBe("separator");
  });
  it("keeps a healthy inspector mounted across an agent switch (no remount, task #3894)", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5 }), makeAgent({ agent_id: 6 })];
    hooksState.settings = { "display.timeline_width_px": 768 };
    hooksState.contextPanelOpen = true;
    const { rerender } = wrap(<HomePage />);
    await screen.findByTestId("inspector-panel");
    expect(inspectorMockState.mounts).toBe(1);
    hooksState.activeId = 6;
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    rerender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <HomePage />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    await screen.findByTestId("inspector-panel");
    // Same mounted instance — no `key=` remount on the agent switch.
    expect(inspectorMockState.mounts).toBe(1);
  });
  it("renders ErrorBoundary fallback when inspector panel throws a render error", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5 })];
    hooksState.settings = { "display.timeline_width_px": 768 };
    hooksState.contextPanelOpen = true;
    inspectorMockState.shouldThrow = true;
    // meiva:note
    // This test asserts the fallback and its reset; the log the boundary and React emit on the
    // way there is theirs, so the test neither silences nor inspects it.
    wrap(<HomePage />);
    expect(await screen.findByText("Something went wrong")).toBeTruthy();
    expect(screen.getByText("Simulated inspector render crash")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Retry" })).toBeTruthy();
  });
  it("resets the inspector ErrorBoundary when activeId changes via resetKey", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5 }), makeAgent({ agent_id: 6 })];
    hooksState.settings = { "display.timeline_width_px": 768 };
    hooksState.contextPanelOpen = true;
    inspectorMockState.shouldThrow = true;
    const { rerender } = wrap(<HomePage />);
    expect(await screen.findByText("Something went wrong")).toBeTruthy();
    inspectorMockState.shouldThrow = false;
    hooksState.activeId = 6;
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    rerender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <HomePage />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    expect(await screen.findByTestId("inspector-panel")).toBeTruthy();
    expect(screen.queryByText("Something went wrong")).toBeNull();
    // Recovery rendered a fresh panel (its first successful mount); the
    // boundary reset did not tear down a healthy tree.
    expect(inspectorMockState.mounts).toBe(1);
  });

  it("collapses the right column independently of Inspector mode", async () => {
    const base = homePageProps();
    const agent = makeAgent({ agent_id: 5 });
    const setContextOpen = vi.fn();
    const setInspectorOpen = vi.fn();
    wrap(
      <HomePageView
        {...base}
        breakpoint={{ isNarrow: false, isLarge: true }}
        agents={{
          ...base.agents,
          agents: [agent],
          activeAgent: agent,
          activeId: 5,
        }}
        contextPanel={{ open: true, setOpen: setContextOpen }}
        inspector={{ setOpen: setInspectorOpen }}
        HeaderBar={({ pinnedRight }) => (
          <header data-testid="header-bar">
            {pinnedRight ? <div data-testid="header-pinned-right">{pinnedRight}</div> : null}
          </header>
        )}
        ContextPanel={({ onCollapse }) => (
          <div data-testid="inspector-panel">
            {onCollapse ? (
              <button type="button" data-testid="inspector-collapse" onClick={onCollapse}>
                collapse
              </button>
            ) : null}
          </div>
        )}
      />,
    );

    expect(await screen.findByTestId("inspector-panel")).toBeTruthy();
    expect(screen.queryByTestId("header-pinned-right")).toBeNull();

    fireEvent.click(screen.getByTestId("inspector-collapse"));
    expect(setContextOpen).toHaveBeenCalledWith(false);
    expect(setInspectorOpen).not.toHaveBeenCalled();
  });
});

it("places only the active agent's pending questions above the composer, outside the timeline", async () => {
  hooksState.activeId = 7;
  hooksState.agents = [makeAgent({ agent_id: 7 })];
  hooksState.timelineItems = [makeItem({ item_id: "2.0", kind: "agent_chat", payload: "Read this update" })];
  setPendingQuestions([7, 8].map((agent_id) => ({
    id: agent_id, agent_id, agent_label: null, title: `Question for ${agent_id}`, content: null,
    created_at: "2026-11-07T00:00:00Z", resolved_at: null,
    question: { type: "text", note_suggestion: "Suggested answer" },
  })));
  wrap(<HomePage />);
  const toggle = await screen.findByRole("button", { name: "1 question waiting" });
  expect(toggle.getAttribute("aria-expanded")).toBe("true");
  expect(screen.getByTestId("timeline").getAttribute("data-item-count")).toBe("1");
  const queue = screen.getByTestId("pending-questions");
  expect(screen.getByTestId("timeline").contains(queue)).toBe(false);
  expect(Boolean(queue.compareDocumentPosition(screen.getByTestId("composer")) & Node.DOCUMENT_POSITION_FOLLOWING)).toBe(true);
  expect(screen.getByRole("heading", { name: "Question for 7" })).toBeTruthy();
  expect(screen.queryByText("Question for 8")).toBeNull();
  expect(queue.querySelectorAll("textarea")).toHaveLength(1);
  fireEvent.click(toggle);
  expect(toggle.getAttribute("aria-expanded")).toBe("false");
});

describe("V2 active turn requires running agent status (spec section 4)", () => {
  it.each([
    { state: "running", agent: { status: "running" }, working: "1", composer: "busy" },
    { state: "idling", agent: { status: "idling" }, working: "0", composer: "idle" },
    { state: "offline", agent: { status: "running", liveness_state: "offline" }, working: "0", composer: "busy" },
  ] as const)("projects an open V2 turn for a $state agent", ({ agent: input, working, composer }) => {
    const activeAgent = makeAgent({ agent_id: 5, ...input });
    const props = homePageProps();
    wrap(
      <HomePageView
        {...props}
        agents={{ ...props.agents, activeId: 5, activeAgent, agents: [activeAgent] }}
        timeline={{
          ...props.timeline,
          turnActive: true,
          activeTurnStartedAt: "2026-12-04T05:00:00.000Z",
        }}
      />,
    );
    expect(screen.getByTestId("timeline").getAttribute("data-turn-active")).toBe(working);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe(composer);
  });
});

it("shows external agent label without header badges and passes display_to_user suggestions in HomePageView", () => {
  const externalUuid = "0190a000-0000-7000-8000-000000009001";
  const api = liveRosterApi(() => Promise.resolve(Response.json({ agents: [] })));
  const props = homePageProps();
  const continuation: LiveContinuationView = {
    address: 9001,
    agent: externalUuid,
    generation: 0,
    label: "Agent #9001 · Architect",
    available: true,
    loading: false,
    items: [makeItem({ item_id: "1", kind: "agent_chat", payload: "Ready for review", user_facing: true })],
    status: null,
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
    <ApiProvider api={api} frozenChat>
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
  const api = liveRosterApi(() => Promise.resolve(Response.json({ agents: [] })));
  const props = homePageProps();
  const continuation: LiveContinuationView = {
    address: 405,
    agent: "0190a000-0000-7000-8000-000000000405",
    generation: 2,
    label: "Agent #405",
    available: true,
    loading: false,
    items: [],
    status: null,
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
      steps: [
        { title: "Build UI", status: "done", blocked_reason: null, status_changed_at: "2026-12-15T09:00:00Z" },
        { title: "Verify tests", status: "in_progress", blocked_reason: null, status_changed_at: "2026-12-15T09:01:00Z" },
      ],
      updated_at: "2026-12-15T09:01:00Z",
      max_visible_items: 6,
    },
  };
  wrap(
    <ApiProvider api={api} frozenChat>
      <HomePageView {...props} selectedAddress={405} continuation={continuation} />
    </ApiProvider>,
  );
}

const follows = (a: Element, b: Element) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);

it("renders AgentStepsCard above the composer in HomePageView when continuation.steps has items", () => {
  renderStepsHome(false);
  expect(screen.getByText("Verify tests")).toBeTruthy();
  expect(follows(screen.getByTestId("agent-steps"), screen.getByTestId("composer"))).toBe(true);
});

it("stacks timeline, steps, pending and composer top to bottom, with steps in flow rather than in the floating dock", () => {
  renderStepsHome(true);
  const timeline = screen.getByTestId("timeline");
  const steps = screen.getByTestId("agent-steps");
  const pending = screen.getByTestId("pending-strip");
  const composer = screen.getByTestId("composer");
  expect(follows(timeline, steps)).toBe(true);
  expect(follows(steps, pending)).toBe(true);
  expect(follows(pending, composer)).toBe(true);

  // The floating dock is absolutely positioned over the timeline; anything inside it covers rows.
  // Steps instead sit in a sibling row of the same column as the timeline and the dock slot, so the
  // timeline viewport ends above them.
  const slot = screen.getByTestId("agent-steps-slot");
  const dock = screen.getByTestId("composer-bottom-dock");
  const surface = screen.getByTestId("timeline-surface");
  expect(dock.contains(steps)).toBe(false);
  expect(dock.contains(pending)).toBe(true);
  expect(slot.parentElement).toBe(surface);
  expect(slot.className).toContain("shrink-0");
  expect(slot.className).not.toMatch(/\babsolute\b/);
  expect(slot.className).not.toMatch(/\bfixed\b/);
  expect(screen.getByTestId("composer-dock-slot").parentElement).toBe(surface);
});

it("keeps steps clear of the dock overhang that pending messages and questions float above the composer", () => {
  // meiva:note
  // jsdom has no layout. Give the two elements this test rendered the heights the home view reads,
  // on the elements themselves rather than on a prototype shared with the rest of the process, and
  // deliver the resize notification a browser would send once their boxes change.
  const defaultResizeObserver = globalThis.ResizeObserver;
  const callbacks = new Set<() => void>();
  class ControlledResizeObserver implements ResizeObserver {
    private readonly deliver = () => this.callback([], this);
    constructor(private readonly callback: ResizeObserverCallback) {}
    observe() {
      callbacks.add(this.deliver);
    }
    unobserve() {
      callbacks.delete(this.deliver);
    }
    disconnect() {
      callbacks.delete(this.deliver);
    }
  }
  globalThis.ResizeObserver = ControlledResizeObserver;
  try {
    renderStepsHome(true);
    Object.defineProperty(screen.getByTestId("composer-bottom-dock"), "offsetHeight", { configurable: true, value: 150 });
    Object.defineProperty(screen.getByTestId("composer-dock-slot"), "offsetHeight", { configurable: true, value: 100 });
    act(() => {
      for (const deliver of callbacks) deliver();
    });
    expect(screen.getByTestId("agent-steps-slot").style.marginBottom).toBe("50px");
  } finally {
    globalThis.ResizeObserver = defaultResizeObserver;
  }
});
