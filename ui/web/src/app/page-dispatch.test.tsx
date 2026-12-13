import { useMemo, type ComponentProps } from "react";
import { timelineGeometry } from "@/test-support/timeline-geometry";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { renderWithBrowser } from "@/test-support/render";
import { ApiProvider, StreamHubProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanupHomePageTest, gatewayWrapper, HomePageView, homePageProps, HomePageBound as HomePage, hooksState, makeAgent, resetHomePageTestState, wrap } from "./page-test-mock";
import { HomePageRoot } from "./page";

import { transport } from "@/test-support/fake-api";
import { Composer } from "@/components/conversation/composer";
import { TimelineView } from "@/components/timeline";
import { fakeBrowser } from "@/lib/browser/testing";
import { USER_SETTING_DEFAULTS, type BackendTimelineItem, type ConversationSnapshotResponse, type RuntimeTimelinePage, type UserMessageFeed } from "@/lib/contracts/types";
import { setCachedImageDimensions } from "@/lib/timeline/image-dimensions-cache";
import { RuntimeTimelinePool } from "@/lib/timeline/runtime-timeline-pool";
import { RuntimeTimelinePoolProvider, useRuntimeTimeline } from "@/lib/timeline/use-runtime-timeline";
import { useStore } from "@/lib/state/store";
import { SseRuntimeContext, type SseRuntime } from "@/lib/transport/useEventStream";
import { StreamHub } from "@/lib/transport/stream/stream-hub";
import { FakeNetwork, FakeTab } from "@/lib/transport/stream/tests/fake-stream";
import { fakeStreamHub, TestStreamProvider } from "@/test-support/fake-stream";
import { deferred } from "@/test-support/deferred";

function composed(): ConversationSnapshotResponse {
  return { pending: [], token_usage: { input_tokens: 0, output_tokens: 0,
    reasoning_tokens: 0, max_input_tokens: 0, soft_compact_tokens: 0, hard_compact_tokens: 0 } };
}

const timelineViewport = () => document.querySelector<HTMLElement>('[data-slot="scroll-area-viewport"]')!;
// meiva:note
// Rows are mounted but hidden until the timeline has placed them.
const rowsShown = () => timelineViewport().querySelector<HTMLElement>("[data-timeline-column]")?.style.visibility !== "hidden";

// meiva:note
// Every frame the reader could see: after each batch of DOM changes (the commit and the layout
// effects that follow it, before the browser would paint), the scroll offset whenever rows are shown.
function recordShownFrames() {
  const tops: number[] = [];
  const sample = () => {
    const viewport = document.querySelector<HTMLElement>('[data-slot="scroll-area-viewport"]');
    if (viewport?.querySelector(".timeline-item") && rowsShown()) tops.push(viewport.scrollTop);
  };
  const observer = new MutationObserver(sample);
  observer.observe(document.body, { subtree: true, childList: true, attributes: true });
  return { tops, sample, stop: () => observer.disconnect() };
}

afterEach(cleanupHomePageTest);
beforeEach(resetHomePageTestState);

describe("sidebar app-entry reset", () => {
  it("resets a loaded collapsed preference when the home surface is entered", () => {
    hooksState.sidebarCollapsed = true;
    wrap(<HomePage />);
    expect(hooksState.setSetting).toHaveBeenCalledWith(
      "display.sidebar_collapsed",
      false,
    );
  });
  it("preserves a collapse that happens after the home surface has mounted", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const view = renderWithBrowser(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={queryClient}>
          <HomePage />
        </QueryClientProvider>
      </WallClockProvider>,
      { wrapper: gatewayWrapper },
    );
    expect(hooksState.setSetting).not.toHaveBeenCalled();
    hooksState.sidebarCollapsed = true;
    view.rerender(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={queryClient}>
          <HomePage />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    expect(hooksState.setSetting).not.toHaveBeenCalled();
  });
});

describe("composerMode derivation", () => {
  it.each(["meiva", "claude_code", "codex", "antigravity"] as const)(
    "offers the same first-message composer for an empty %s conversation",
    (harness) => {
      const activeAgent = makeAgent({ agent_id: 5, harness, status: "idling" });
      const props = homePageProps();
      wrap(
        <HomePageView
          {...props}
          agents={{ ...props.agents, agents: [activeAgent], activeAgent, activeId: 5 }}
          Composer={Composer}
        />,
      );
      expect(screen.getByPlaceholderText("Send the first message")).toBeTruthy();
    },
  );

  it("continues a hidden conversation from the ordinary Composer", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling", display_to_user: false })];
    wrap(<HomePageView {...homePageProps()} Composer={Composer} />);

    const input = screen.getByPlaceholderText("Send the first message");
    fireEvent.change(input, { target: { value: "Continue our conversation" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalledExactlyOnceWith(
      5,
      "Continue our conversation",
      expect.any(String),
      undefined,
    ));
  });
  it("activeId + turnActive=true → busy", () => {
    hooksState.activeId = 5;
    hooksState.agents = [
      makeAgent({ agent_id: 5, status: "running" }),
    ];
    hooksState.turnActive = true;
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("busy");
  });
  it("idling agent with turnActive=false → idle", () => {
    hooksState.activeId = 5;
    hooksState.agents = [
      makeAgent({ agent_id: 5, status: "idling" }),
    ];
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("idle");
  });
  it("status='running' + turnActive=false → busy (Stop available between actions)", () => {
    hooksState.activeId = 5;
    hooksState.agents = [
      makeAgent({ agent_id: 5, status: "running" }),
    ];
    hooksState.turnActive = false;
    wrap(<HomePage />);
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("busy");
  });
  it("TimelineView waits for a V2 turn while the agent reports running", () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "running" })];
    hooksState.turnActive = false;
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").getAttribute("data-turn-active")).toBe("0");
  });
  it("TimelineView receives busy=false when idle and no turn in flight", () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling" })];
    hooksState.turnActive = false;
    wrap(<HomePage />);
    expect(screen.getByTestId("timeline").getAttribute("data-turn-active")).toBe("0");
  });
});

describe("Spawn flow", () => {
  it("spawn succeeds → focusComposer is called", async () => {
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("sidebar-spawn"));
    await waitFor(() => expect(hooksState.focusComposer).toHaveBeenCalled());
  });
  it("spawn returns null → focusComposer not called", async () => {
    hooksState.spawn = vi.fn().mockResolvedValue(null);
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("sidebar-spawn"));
    await waitFor(() => expect(hooksState.spawn).toHaveBeenCalled());
    expect(hooksState.focusComposer).not.toHaveBeenCalled();
  });
});

describe("UploadButton receives activeId", () => {
  it("activeId=null → upload-button data-agent-id 'null'", () => {
    wrap(<HomePage />);
    expect(screen.getByTestId("upload-button").getAttribute("data-agent-id")).toBe("null");
  });
  it("activeId=7 → upload-button data-agent-id '7'", () => {
    hooksState.activeId = 7;
    wrap(<HomePage />);
    expect(screen.getByTestId("upload-button").getAttribute("data-agent-id")).toBe("7");
  });
});

describe("model capability notice & unified file staging", () => {
  it("explains unknown model capabilities while text, stop and file staging remain available", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, supports_vision: null, status: "running" })];
    wrap(<HomePage />);
    expect(screen.getByText("Model capabilities are unavailable. You can still send text or request a stop.")).toBeTruthy();
    expect(screen.getByTestId("composer").getAttribute("data-mode")).toBe("busy");
    fireEvent.click(screen.getByTestId("composer-send-plain"));
    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalled());
    fireEvent.click(screen.getByTestId("composer-stop"));
    await waitFor(() => expect(transport.interrupt).toHaveBeenCalledWith(5));
    expect(hooksState.agents[0].status).toBe("running");
    fireEvent.click(screen.getByTestId("upload-button"));
    expect(screen.getByTestId("composer").getAttribute("data-stage-seq")).toBe("1");
    expect(screen.getByTestId("composer").getAttribute("data-stage-files")).toBe("picked.txt");
  });

  it.each(["claude_code", "codex"] as const)("keeps file staging for %s harnesses", (harness) => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, harness, supports_vision: true })];
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("upload-button"));
    expect(screen.getByTestId("composer").getAttribute("data-stage-files")).toBe("picked.txt");
  });
});

describe("multi-command dispatch", () => {
  it("sends one message for two space-separated commands", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling" })];
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("composer-send-multi"));
    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalledTimes(1));
    expect(transport.sendMessage).toHaveBeenCalledWith(
      5,
      "/compact /update",
      expect.any(String),
      undefined,
    );
  });
  it("sends command arguments verbatim in that one message", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling" })];
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("composer-send-multi-args"));
    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalledTimes(1));
    expect(transport.sendMessage).toHaveBeenCalledWith(
      5,
      "/search hello world /compact",
      expect.any(String),
      undefined,
    );
  });
  it("sends a single message for plain text (no slash prefix)", async () => {
    hooksState.activeId = 5;
    hooksState.agents = [makeAgent({ agent_id: 5, status: "idling" })];
    wrap(<HomePage />);
    fireEvent.click(screen.getByTestId("composer-send-plain"));
    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalledTimes(1));
    expect(transport.sendMessage).toHaveBeenCalledWith(
      5,
      "plain text",
      expect.any(String),
      undefined,
    );
  });
});

describe("feature.reloadReadingRestore on HomePageView", () => {
  it("short-circuits all Browser.session reading-bookmark reads and writes when feature.reloadReadingRestore is false", () => {
    let localTop = 0;
    const localCallbacks = new Set<() => void>();
    const localGeometry = timelineGeometry({
      top: () => localTop,
      setTop: (value) => {
        localTop = value;
      },
      height: () => 5000,
      resizeCallbacks: localCallbacks,
    });
    function LocalMeasuredTimeline(props: ComponentProps<typeof TimelineView>) {
      return (
        <div {...localGeometry.root}>
          <TimelineView {...props} viewportObserverFactory={localGeometry.observer} />
        </div>
      );
    }
    const localViewport = timelineViewport;
    const localResize = () => {
      act(() => {
        localCallbacks.forEach((deliver) => deliver());
      });
    };
    const localReadingOffset = (id: string) => {
      const node = localViewport().querySelector(`.timeline-item[data-item-id="${id}"]`);
      return node
        ? Math.round(node.getBoundingClientRect().top - localViewport().getBoundingClientRect().top)
        : null;
    };

    const baseBrowser = fakeBrowser({ session: {} });
    const bookmarkReads: string[] = [];
    const bookmarkWrites: string[] = [];
    const BOOKMARKS_KEY = "meiva.timeline.reading-bookmarks.v1";
    baseBrowser.session.write(
      BOOKMARKS_KEY,
      JSON.stringify({
        "42": {
          readingLocator: "loc-3",
          itemId: "3.0",
          rank: 0,
          viewportTop: -100,
          scrollTop: 700,
          savedAt: 1000,
        },
      }),
    );
    const browser = {
      ...baseBrowser,
      session: {
        read(key: string) {
          if (key === BOOKMARKS_KEY) bookmarkReads.push(key);
          return baseBrowser.session.read(key);
        },
        write(key: string, value: string) {
          if (key === BOOKMARKS_KEY) bookmarkWrites.push(key);
          return baseBrowser.session.write(key, value);
        },
        remove(key: string) {
          if (key === BOOKMARKS_KEY) bookmarkWrites.push(`remove:${key}`);
          return baseBrowser.session.remove(key);
        },
      },
    };

    const agent = makeAgent({ agent_id: 42, status: "idling" });
    const locatedItems: BackendTimelineItem[] = Array.from({ length: 16 }, (_, idx) => ({
      item_id: `${idx + 1}.0`,
      kind: "agent_chat",
      payload: `Reply ${idx + 1}`,
      source: null,
      created_at: null,
      inbound_id: null,
      show_timestamp: false,
      reading_locator: `loc-${idx + 1}`,
    }));
    transport.getPendingMessages.mockResolvedValue([]);
    transport.getAgentQuestions.mockResolvedValue([]);

    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
    });
    const renderHome = (enabled: boolean, settingsLoading: boolean, bfcacheId: string) => {
      const props = homePageProps();
      return (
        <WallClockProvider wallNow={() => 2000}>
          <QueryClientProvider client={qc}>
            <HomePageView
              {...props}
              bfcacheId={bfcacheId}
              agents={{ ...props.agents, activeId: 42, activeAgent: agent, agents: [agent] }}
              settings={{
                settings: {
                  ...USER_SETTING_DEFAULTS,
                  "behavior.replySuggestions": false,
                  "feature.reloadReadingRestore": enabled,
                },
                isLoading: settingsLoading,
              }}
              timeline={{ ...props.timeline, items: locatedItems, sourceReady: true, isLoading: false }}
              TimelineView={LocalMeasuredTimeline}
            />
          </QueryClientProvider>
        </WallClockProvider>
      );
    };

    // meiva:note
    // Cold reload where settings start loading=true, then resolve with feature.reloadReadingRestore=false.
    const disabledView = renderWithBrowser(renderHome(false, true, "reload-disabled-1"), {
      browser,
      wrapper: gatewayWrapper,
    });
    expect(bookmarkReads).toEqual([]);
    expect(bookmarkWrites).toEqual([]);

    disabledView.rerender(renderHome(false, false, "reload-disabled-1"));
    localResize();
    expect(localViewport().scrollTop).toBe(4400);
    act(() => {
      localViewport().scrollTop = 900;
      fireEvent.scroll(localViewport());
    });
    expect(localReadingOffset("4.0")).toBe(0);
    disabledView.unmount();
    expect(bookmarkReads).toEqual([]);
    expect(bookmarkWrites).toEqual([]);

    // meiva:note
    // The page's own memory still returns the reader with the reload bookmark disabled.
    localTop = 0;
    const returnView = renderWithBrowser(renderHome(false, false, "reload-disabled-1"), {
      browser,
      wrapper: gatewayWrapper,
    });
    expect(localViewport().scrollTop).toBe(900);
    expect(localReadingOffset("4.0")).toBe(0);
    returnView.unmount();
    expect(bookmarkReads).toEqual([]);
    expect(bookmarkWrites).toEqual([]);

    // meiva:note
    // Enabled reload reads the stored session bookmark and opens on its row and offset.
    localTop = 0;
    const frames = recordShownFrames();
    renderWithBrowser(renderHome(true, false, "reload-enabled-2"), {
      browser,
      wrapper: gatewayWrapper,
    });
    frames.sample();
    expect(bookmarkReads.length).toBeGreaterThan(0);
    expect(localViewport().scrollTop).toBe(700);
    expect(localReadingOffset("3.0")).toBe(-100);
    localResize();
    frames.sample();
    frames.stop();
    expect(localViewport().scrollTop).toBe(700);
    expect(new Set(frames.tops)).toEqual(new Set([700]));
  });
});

describe("home server-authoritative send lifecycle", () => {
  it("shows submitted text immediately and shows it as pending on the POST receipt before a queue read returns", async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    queryClient.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
    queryClient.setQueryData(["config", null], { fields: [] });
    queryClient.setQueryData(["pending", 88], []);
    transport.getConfig.mockResolvedValue({ fields: [] });
    const pendingRead = deferred<Awaited<ReturnType<typeof transport.getPendingMessages>>>();
    transport.getPendingMessages.mockImplementation(() => pendingRead.promise);
    transport.getAgentQuestions.mockResolvedValue([]);
    transport.getCommands.mockResolvedValue([]);

    const pendingSend = Promise.withResolvers<{ inbound_id: number; status: "running"; duplicate: boolean }>();
    let sendCalls = 0;
    transport.sendMessage.mockImplementation(() => {
      sendCalls += 1;
      return sendCalls === 1 ? Promise.reject(new Error("boom")) : pendingSend.promise;
    });

    const showError = vi.fn();
    const { hub } = fakeStreamHub();
    const agent = makeAgent({ agent_id: 88, status: "idling" });
    const props = homePageProps();
    const view = renderWithBrowser(
      <QueryClientProvider client={queryClient}>
        <ApiProvider api={transport}>
          <StreamHubProvider hub={hub}>
            <WallClockProvider wallNow={() => 200_000}>
              <TestStreamProvider>
                <HomePageView
                  {...props}
                  showError={showError}
                  agents={{ ...props.agents, activeId: 88, activeAgent: agent, agents: [agent] }}
                  timeline={{ ...props.timeline, items: [], turnActive: false, sourceReady: true }}
                  TimelineView={TimelineView}
                  Composer={Composer}
                />
              </TestStreamProvider>
            </WallClockProvider>
          </StreamHubProvider>
        </ApiProvider>
      </QueryClientProvider>,
      { browser: fakeBrowser() },
    );

    const input = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(input, { target: { value: "server truth" } });
    fireEvent.keyDown(input, { key: "Enter" });

    await waitFor(() => expect(showError).toHaveBeenCalledWith(expect.stringContaining("Send failed")));
    expect(input.value).toBe("server truth");
    expect(screen.queryByTestId("pending-strip")).toBeNull();
    expect(screen.queryByTestId("user-message-bubble")).toBeNull();
    expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

    fireEvent.keyDown(input, { key: "Enter" });
    expect(screen.getByTestId("pending-sending-chat").textContent).toBe("server truth");
    expect(screen.getByRole("status", { name: "" }).textContent).toBe("Sending…");
    expect(screen.queryByText("1 pending")).toBeNull();
    await waitFor(() => expect(transport.sendMessage).toHaveBeenCalledTimes(2));
    expect(transport.sendMessage.mock.calls[1][2]).toMatch(/^web-send:/);
    expect(transport.sendMessage.mock.calls[1][2]).toBe(transport.sendMessage.mock.calls[0][2]);
    expect(screen.getByTestId<HTMLButtonElement>("composer-send").disabled).toBe(true);
    expect(screen.queryByTestId("user-message-bubble")).toBeNull();

    act(() => {
      pendingSend.resolve({ inbound_id: 99, status: "running", duplicate: false });
    });
    await waitFor(() => expect(input.value).toBe(""));
    expect(screen.queryByTestId("pending-sending-chat")).toBeNull();
    expect(screen.getByTestId("pending-strip").textContent).toContain("server truth");
    expect(screen.getByText("1 pending")).toBeDefined();
    await waitFor(() => {
      expect(hooksState.retryTimeline).toHaveBeenCalledTimes(1);
      expect(transport.getPendingMessages).toHaveBeenCalled();
    });
    act(() => {
      pendingRead.resolve([]);
    });
    await waitFor(() => expect(screen.queryByTestId("pending-strip")).toBeNull());

    view.unmount();
    queryClient.clear();
  });
});

describe("warm V2 agent switches without flash", () => {
  function makeV2Tail(
    agentId: number,
    entries: readonly { seq: string; kind: "input" | "reply"; text: string; images?: string[]; image_dimensions?: { width: number; height: number }[] }[],
  ): RuntimeTimelinePage {
    const headSeq = entries.at(-1)?.seq ?? "0";
    return {

      server_now: "2026-12-02T00:00:05.000Z",
      head_seq: headSeq,
      scanned_through: headSeq,
      retention_floor: "0",
      active_context_id: `ctx-${agentId}`,
      active_epoch: 0,
      active_turn_id: null,
      active_turn_started_at: null,
      fence: [],
      fence_after_seq: null,
      older_before_seq: null,
      reset_window: false,
      quote_eligible: [],
      delivery_mode: "prefix",
      items: entries.map((entry) => ({
        schema_version: 2,
        agent_id: agentId,
        seq: entry.seq,
        epoch: 0,
        context_id: `ctx-${agentId}`,
        kind: entry.kind,
        source_key: `${entry.seq}.0`,
        turn_id: null,
        block_id: null,
        provenance: "native",
        started_at: "2026-12-02T00:00:00.000Z",
        ended_at: "2026-12-02T00:00:01.000Z",
        body_state: "available",
        body: entry.kind === "input"
          ? {
              type: "input",
              text: entry.text,
              source: "user",
              inbound_id: Number(entry.seq),
              created_at: "2026-12-02T00:00:00Z",
              ...(entry.images ? { images: entry.images } : {}),
              ...(entry.image_dimensions ? { image_dimensions: entry.image_dimensions } : {}),
            }
          : {
              type: "reply",
              text: entry.text,
              user_facing: true,
              publication_key: `pub-${agentId}-${entry.seq}`,
              created_at: "2026-12-02T00:00:01Z",
            },
      })),
    };
  }

  it("A -> B -> A between two warm V2 agents never hides the timeline or mounts cold-load-spinner while /user-messages is in flight", async () => {
    const pageA = makeV2Tail(101, [
      { seq: "1", kind: "input", text: "Prompt A" },
      { seq: "2", kind: "reply", text: "Reply A" },
    ]);
    const pageB = makeV2Tail(102, [
      { seq: "1", kind: "input", text: "Prompt B" },
      { seq: "2", kind: "reply", text: "Reply B" },
    ]);

    let timelineRequests = 0;
    const heldFeeds: ReturnType<typeof deferred<UserMessageFeed>>[] = [];
    let holdFeeds = false;

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
    client.setQueryData(["config", null], { fields: [] });
    transport.getConfig.mockResolvedValue({ fields: [] });
    transport.getPendingMessages.mockResolvedValue([]);
    transport.getAgentQuestions.mockResolvedValue([]);
    transport.getToUser.mockResolvedValue({ content: null, version: null, modified_at: null, legacy_html: false });
    transport.getRuntimeTimeline.mockImplementation((agentId) => {
      timelineRequests += 1;
      return Promise.resolve(agentId === 101 ? pageA : pageB);
    });
    transport.getUserMessages.mockImplementation(() => {
      if (!holdFeeds) return Promise.resolve({ mode: "prefix", seen_id: 0, items: [] });
      const pending = deferred<UserMessageFeed>();
      heldFeeds.push(pending);
      return pending.promise;
    });

    const pool = new RuntimeTimelinePool(transport, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 101, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 102, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });
    const un1 = pool.select(101, { isVisible: true });
    await waitFor(() => expect(pool.getView(101).fresh).toBe(true));
    un1();
    const un2 = pool.select(102, { isVisible: true });
    await waitFor(() => expect(pool.getView(102).fresh).toBe(true));
    un2();

    const { hub } = fakeStreamHub();
    const agentA = makeAgent({ agent_id: 101, status: "idling", has_unread_user_messages: false });
    const agentB = makeAgent({ agent_id: 102, status: "idling", has_unread_user_messages: false });
    const entry = "warm-v2-switch-no-flash";

    function V2Home({ id }: { id: number }) {
      const timeline = useRuntimeTimeline(id, { isVisible: true });
      const props = homePageProps();
      const activeAgent = id === 101 ? agentA : agentB;
      return (
        <HomePageView
          {...props}
          bfcacheId={entry}
          settings={{ settings: { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false }, isLoading: false }}
          agents={{ ...props.agents, activeId: id, activeAgent, agents: [agentA, agentB] }}
          timeline={timeline}
          TimelineView={TimelineView}
        />
      );
    }

    const wrapV2 = (id: number) => (
      <QueryClientProvider client={client}>
        <WallClockProvider wallNow={() => 2_000}>
          <ApiProvider api={transport}>
            <StreamHubProvider hub={hub}>
              <RuntimeTimelinePoolProvider pool={pool}>
                <TestStreamProvider>
                  <V2Home id={id} />
                </TestStreamProvider>
              </RuntimeTimelinePoolProvider>
            </StreamHubProvider>
          </ApiProvider>
        </WallClockProvider>
      </QueryClientProvider>
    );

    const view = renderWithBrowser(wrapV2(101));
    try {
      await waitFor(() => expect(screen.getByText("Reply A")).toBeTruthy());
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();

      holdFeeds = true;
      timelineRequests = 0;

      view.rerender(wrapV2(102));
      expect(screen.getByText("Reply B")).toBeTruthy();
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();

      let sawHidden = false;
      let sawSpinner = false;
      const sampleFlash = () => {
        const col = document.querySelector<HTMLElement>("[data-timeline-column]");
        if (col?.style.visibility === "hidden") sawHidden = true;
        if (document.querySelector('[data-testid="cold-load-spinner"]')) sawSpinner = true;
      };
      const observer = new MutationObserver(sampleFlash);
      observer.observe(document.body, { subtree: true, childList: true, attributes: true });

      view.rerender(wrapV2(101));
      sampleFlash();
      await Promise.resolve();
      sampleFlash();
      observer.disconnect();

      expect(screen.getByText("Reply A")).toBeTruthy();
      expect(rowsShown()).toBe(true);
      expect(sawHidden).toBe(false);
      expect(sawSpinner).toBe(false);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();
      expect(timelineRequests).toBe(0);
      expect(heldFeeds.length).toBeGreaterThanOrEqual(2);

      await act(async () => {
        for (const pending of heldFeeds) pending.resolve({ mode: "prefix", seen_id: 0, items: [] });
        await Promise.resolve();
      });
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();
    } finally {
      view.unmount();
      pool.dispose();
      client.clear();
    }
  });

  it.each([
    { rosterUnread: true, label: "roster marks unread" },
    { rosterUnread: false, label: "roster is stale quiet while V2 pool received the new reply" },
  ])("preserves unread-reveal on warm V2 tail return when a new reply arrived while away ($label)", async ({ rosterUnread }) => {
    const initialA = makeV2Tail(201, [
      { seq: "1", kind: "input", text: "Old prompt A" },
      { seq: "2", kind: "reply", text: "Old reply A" },
    ]);
    const updatedA = makeV2Tail(201, [
      { seq: "3", kind: "input", text: "New prompt A" },
      { seq: "4", kind: "reply", text: "New unread reply A" },
    ]);
    const pageB = makeV2Tail(202, [
      { seq: "1", kind: "reply", text: "Reply B" },
    ]);

    let feedGate: ReturnType<typeof deferred<UserMessageFeed>> | null = null;
    const seenCalls: number[] = [];

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
    client.setQueryData(["config", null], { fields: [] });
    transport.getConfig.mockResolvedValue({ fields: [] });
    transport.getPendingMessages.mockResolvedValue([]);
    transport.getAgentQuestions.mockResolvedValue([]);
    transport.getToUser.mockResolvedValue({ content: null, version: null, modified_at: null, legacy_html: false });
    transport.getRuntimeTimeline.mockImplementation((agentId, selector) => {
      if (agentId === 201 && selector && "after_seq" in selector) return Promise.resolve(updatedA);
      return Promise.resolve(agentId === 201 ? initialA : pageB);
    });
    transport.getUserMessages.mockImplementation(() => {
      if (feedGate) return feedGate.promise;
      return Promise.resolve({ mode: "prefix", seen_id: 1, items: [] });
    });
    transport.writePublicationReadState.mockImplementation((_id, body) => {
      if (body.action === "advance_seen") seenCalls.push(body.up_to_id);
      return Promise.resolve({ state: "applied", seen_id: body.action === "advance_seen" ? body.up_to_id : 0, manual_unread_revision: null });
    });

    const pool = new RuntimeTimelinePool(transport, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 201, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 202, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });
    const un1 = pool.select(201, { isVisible: true });
    await waitFor(() => expect(pool.getView(201).fresh).toBe(true));
    un1();
    const un2 = pool.select(202, { isVisible: true });
    await waitFor(() => expect(pool.getView(202).fresh).toBe(true));
    un2();

    let top = 0;
    const resizeCallbacks = new Set<() => void>();
    const geometry = timelineGeometry({
      top: () => top,
      setTop: (value) => { top = value; },
      height: () => 5000,
      resizeCallbacks,
    });
    function MeasuredV2Timeline(props: ComponentProps<typeof TimelineView>) {
      return <div {...geometry.root}><TimelineView {...props} viewportObserverFactory={geometry.observer} /></div>;
    }

    const { hub } = fakeStreamHub();
    const entry = `warm-v2-unread-${rosterUnread}`;

    function V2Home({ id, unreadA }: { id: number; unreadA: boolean }) {
      const timeline = useRuntimeTimeline(id, { isVisible: true });
      const props = homePageProps();
      const agentA = makeAgent({ agent_id: 201, agent_uuid: "0190a000-0000-7000-8000-000000000201", status: "idling", has_unread_user_messages: unreadA });
      const agentB = makeAgent({ agent_id: 202, agent_uuid: "0190a000-0000-7000-8000-000000000202", status: "idling", has_unread_user_messages: false });
      return (
        <HomePageView
          {...props}
          bfcacheId={entry}
          settings={{ settings: { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false }, isLoading: false }}
          agents={{ ...props.agents, activeId: id, activeAgent: id === 201 ? agentA : agentB, agents: [agentA, agentB] }}
          timeline={timeline}
          TimelineView={MeasuredV2Timeline}
        />
      );
    }

    const wrapV2 = (id: number, unreadA = false) => (
      <QueryClientProvider client={client}>
        <WallClockProvider wallNow={() => 2_000}>
          <ApiProvider api={transport}>
            <StreamHubProvider hub={hub}>
              <RuntimeTimelinePoolProvider pool={pool}>
                <TestStreamProvider>
                  <V2Home id={id} unreadA={unreadA} />
                </TestStreamProvider>
              </RuntimeTimelinePoolProvider>
            </StreamHubProvider>
          </ApiProvider>
        </WallClockProvider>
      </QueryClientProvider>
    );

    const view = renderWithBrowser(wrapV2(201, false));
    try {
      await waitFor(() => expect(screen.getByText("Old reply A")).toBeTruthy());
      expect(rowsShown()).toBe(true);

      view.rerender(wrapV2(202, false));
      await waitFor(() => expect(screen.getByText("Reply B")).toBeTruthy());

      pool.handleTimelineSignal({ role: "timeline_head", agent_id: 201, head_seq: "4", freshness: "fresh" });
      await waitFor(() => expect(pool.getView(201).items.some((item) => item.payload === "New unread reply A")).toBe(true));
      await waitFor(() => expect(pool.getView(201).fresh).toBe(true));

      feedGate = deferred<UserMessageFeed>();
      top = 0;
      view.rerender(wrapV2(201, rosterUnread));

      expect(rowsShown()).toBe(false);
      expect(seenCalls).toEqual([]);

      await act(async () => {
        feedGate!.resolve({
          mode: "prefix",
          seen_id: 1,
          items: [{
            id: 5,
            agent_id: 201,
            mode: "prefix",
            source_key: "pub-201-4",
            content: "New unread reply A",
            suggestions: [],
            created_at: "2026-12-02T00:00:01Z",
            seen: false,
          }],
        });
        await Promise.resolve();
      });

      await waitFor(() => expect(rowsShown()).toBe(true));
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();
      const promptNode = timelineViewport().querySelector<HTMLElement>('.timeline-item[data-item-id="3.0"]');
      expect(promptNode).not.toBeNull();
      const offset = Math.round(promptNode!.getBoundingClientRect().top - timelineViewport().getBoundingClientRect().top);
      expect(offset).toBe(56);
      await waitFor(() => expect(seenCalls).toEqual([5]));
    } finally {
      view.unmount();
      pool.dispose();
      client.clear();
    }
  });

  it("A -> B -> A between warm V2 agents with cached images never hides the timeline or mounts cold-load-spinner", async () => {
    const thumbUrl = "/api/agents/301/uploads/cached/0";
    const mdUrl = "https://example.com/cached-chart.png";
    setCachedImageDimensions(thumbUrl, 640, 320);
    setCachedImageDimensions(mdUrl, 480, 240);

    const pageA = makeV2Tail(301, [
      { seq: "1", kind: "input", text: "See screenshot", images: [thumbUrl], image_dimensions: [{ width: 640, height: 320 }] },
      { seq: "2", kind: "reply", text: `Chart: ![chart](${mdUrl})` },
    ]);
    const pageB = makeV2Tail(302, [
      { seq: "1", kind: "reply", text: "Other warm V2 agent" },
    ]);

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
    client.setQueryData(["config", null], { fields: [] });
    transport.getConfig.mockResolvedValue({ fields: [] });
    transport.getPendingMessages.mockResolvedValue([]);
    transport.getAgentQuestions.mockResolvedValue([]);
    transport.getToUser.mockResolvedValue({ content: null, version: null, modified_at: null, legacy_html: false });
    transport.getRuntimeTimeline.mockImplementation((agentId) =>
      Promise.resolve(agentId === 301 ? pageA : pageB),
    );
    transport.getUserMessages.mockImplementation(() => new Promise<UserMessageFeed>(() => undefined));

    const pool = new RuntimeTimelinePool(transport, () => 1_000);
    pool.setVisibleRoster([
      { agent_id: 301, display_to_user: true, last_active_at: "2026-12-02T00:00:02Z" },
      { agent_id: 302, display_to_user: true, last_active_at: "2026-12-02T00:00:01Z" },
    ]);
    pool.handleConnectionEvent({ type: "open" });
    const un1 = pool.select(301, { isVisible: true });
    await waitFor(() => expect(pool.getView(301).fresh).toBe(true));
    un1();
    const un2 = pool.select(302, { isVisible: true });
    await waitFor(() => expect(pool.getView(302).fresh).toBe(true));
    un2();

    const { hub } = fakeStreamHub();
    const agentA = makeAgent({ agent_id: 301, status: "idling", has_unread_user_messages: false });
    const agentB = makeAgent({ agent_id: 302, status: "idling", has_unread_user_messages: false });

    function V2Home({ id }: { id: number }) {
      const timeline = useRuntimeTimeline(id, { isVisible: true });
      const props = homePageProps();
      return (
        <HomePageView
          {...props}
          bfcacheId="warm-v2-cached-images"
          settings={{ settings: { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false }, isLoading: false }}
          agents={{ ...props.agents, activeId: id, activeAgent: id === 301 ? agentA : agentB, agents: [agentA, agentB] }}
          timeline={timeline}
          TimelineView={TimelineView}
        />
      );
    }

    const wrapV2 = (id: number) => (
      <QueryClientProvider client={client}>
        <WallClockProvider wallNow={() => 2_000}>
          <ApiProvider api={transport}>
            <StreamHubProvider hub={hub}>
              <RuntimeTimelinePoolProvider pool={pool}>
                <TestStreamProvider>
                  <V2Home id={id} />
                </TestStreamProvider>
              </RuntimeTimelinePoolProvider>
            </StreamHubProvider>
          </ApiProvider>
        </WallClockProvider>
      </QueryClientProvider>
    );

    const view = renderWithBrowser(wrapV2(301));
    try {
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();

      view.rerender(wrapV2(302));
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();

      view.rerender(wrapV2(301));
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();
    } finally {
      view.unmount();
      pool.dispose();
      client.clear();
    }
  });

  it("keeps the visible=true&timeline=2 SSE open across active -> unmigrated -> active switches without pool invalidation or flash", async () => {
    const net = new FakeNetwork();
    const tab = new FakeTab({ network: net, capability: "shared", wallNow: () => 2_000, secureContext: true });
    const hub = new StreamHub(
      tab.transport,
      { checkAuth: vi.fn().mockResolvedValue({ authenticated: true }), sessionInvalid: vi.fn() },
      "http://gateway.test",
    );

    const v2Agent = makeAgent({ agent_id: 401, status: "idling", has_unread_user_messages: false });
    const unmigratedAgent = makeAgent({ agent_id: 402, status: "idling", has_unread_user_messages: false });
    const v2Page = makeV2Tail(401, [
      { seq: "1", kind: "input", text: "V2 prompt" },
      { seq: "2", kind: "reply", text: "V2 warm reply" },
    ]);
    const unmigratedPage = makeV2Tail(402, []);
    unmigratedPage.active_epoch = null;
    unmigratedPage.active_context_id = null;

    const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
    client.setQueryData(["agents"], { agents: [v2Agent, unmigratedAgent], ancestors: [] });
    client.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
    client.setQueryData(["config", null], { fields: [] });
    transport.getAgentRoster.mockResolvedValue({ agents: [v2Agent, unmigratedAgent], ancestors: [] });
    transport.getConfig.mockResolvedValue({ fields: [] });
    transport.getSettings.mockResolvedValue({ settings: [] });
    transport.getPendingMessages.mockResolvedValue([]);
    transport.getAgentQuestions.mockResolvedValue([]);
    transport.getToUser.mockResolvedValue({ content: null, version: null, modified_at: null, legacy_html: false });
    transport.getTokenUsage.mockResolvedValue({
      input_tokens: 0, output_tokens: 0, reasoning_tokens: 0,
      max_input_tokens: 0, soft_compact_tokens: 0, hard_compact_tokens: 0,
    });
    transport.getFiringAlerts.mockResolvedValue({ alerts: [], count: 0 });
    transport.getUserMessages.mockResolvedValue({ mode: "prefix", seen_id: 0, items: [] });
    transport.getConversationSnapshot.mockResolvedValue(composed());

    const v2Calls: { agentId: number; selector: unknown }[] = [];
    transport.getRuntimeTimeline.mockImplementation((agentId, selector) => {
      v2Calls.push({ agentId, selector });
      if (agentId === 402) return Promise.resolve(unmigratedPage);
      return Promise.resolve(v2Page);
    });

    const pool = new RuntimeTimelinePool(transport, () => 1_000);
    useStore.setState({ activeId: 401 });

    const bumpReconnect = () => undefined;
    function Harness() {
      const activeId = useStore((s) => typeof s.activeId === "number" ? s.activeId : null);
      const sseRuntime: SseRuntime = useMemo(() => ({
        authStatus: "authenticated",
        isVisible: true,
        activeId,
        reconnectNonce: 0,
        bumpReconnect,
        mergedChannels: [],
      }), [activeId]);
      return (
        <QueryClientProvider client={client}>
          <WallClockProvider wallNow={() => 2_000}>
            <ApiProvider api={transport}>
              <StreamHubProvider hub={hub}>
                <SseRuntimeContext.Provider value={sseRuntime}>
                  <RuntimeTimelinePoolProvider pool={pool}>
                    <HomePageRoot bfcacheId="unmigrated-timeline-switch" />
                  </RuntimeTimelinePoolProvider>
                </SseRuntimeContext.Provider>
              </StreamHubProvider>
            </ApiProvider>
          </WallClockProvider>
        </QueryClientProvider>
      );
    }

    const view = renderWithBrowser(<Harness />, { browser: fakeBrowser({ href: "http://gateway.test/?agent_id=401" }) });
    try {
      await waitFor(() => expect(tab.sources).toHaveLength(1));
      const initialUrl = new URL(tab.sources[0].url, "http://gateway.test");
      expect(initialUrl.pathname).toBe("/api/stream");
      expect(initialUrl.searchParams.get("visible")).toBe("true");
      expect(initialUrl.searchParams.get("timeline")).toBe("2");

      act(() => tab.sources[0].open());
      await waitFor(() => expect(pool.getView(401).fresh).toBe(true));
      await waitFor(() => expect(screen.getByText("V2 warm reply")).toBeTruthy());

      act(() => useStore.setState({ activeId: 402 }));
      await waitFor(() => expect(screen.getByText("Earlier history for this agent was not migrated to the new timeline.")).toBeTruthy());
      expect(tab.sources).toHaveLength(1);
      expect(tab.sources[0].readyState).toBe(1);

      v2Calls.length = 0;
      transport.getUserMessages.mockImplementation(() => new Promise<UserMessageFeed>(() => undefined));

      act(() => useStore.setState({ activeId: 401 }));
      expect(screen.getByText("V2 warm reply")).toBeTruthy();
      expect(rowsShown()).toBe(true);
      expect(screen.queryByTestId("cold-load-spinner")).toBeNull();
      expect(pool.getView(401).fresh).toBe(true);
      expect(tab.sources).toHaveLength(1);
      expect(v2Calls).toEqual([]);
    } finally {
      view.unmount();
      hub.dispose();
      pool.dispose();
      client.clear();
      useStore.setState({ activeId: null });
    }
  });

  it("stops showing Working and stops ticking when a V2 agent becomes idling despite an unclosed turn in store", async () => {
    vi.useFakeTimers();
    try {
      const baseLocalMs = Date.parse("2026-12-04T05:10:00.000Z");
      vi.setSystemTime(baseLocalMs);
      const serverNow = "2026-12-04T05:10:15.000Z";
      const page: RuntimeTimelinePage = {

        head_seq: "2",
        scanned_through: "2",
        retention_floor: "0",
        active_context_id: "ctx-1",
        active_epoch: 1,
        active_turn_id: "turn-open",
        active_turn_started_at: "2026-12-04T05:10:00.000Z",
        server_now: serverNow,
        fence: [],
        fence_after_seq: null,
        older_before_seq: null,
        reset_window: false,
        quote_eligible: [],
        delivery_mode: "prefix",
        active_drafts: [],
        items: [
          {
            schema_version: 2,
            agent_id: 501,
            seq: "1",
            epoch: 1,
            context_id: "ctx-1",
            kind: "input",
            source_key: "sk-1",
            turn_id: "turn-open",
            block_id: null,
            provenance: "native",
            started_at: "2026-12-04T05:10:00.000Z",
            ended_at: "2026-12-04T05:10:00.000Z",
            body_state: "available",
            body: { type: "input", text: "Do work", source: "user", inbound_id: 1, created_at: "2026-12-04T05:10:00.000Z" },
          },
          {
            schema_version: 2,
            agent_id: 501,
            seq: "2",
            epoch: 1,
            context_id: "ctx-1",
            kind: "reasoning",
            source_key: "sk-2",
            turn_id: "turn-open",
            block_id: null,
            provenance: "native",
            started_at: "2026-12-04T05:10:02.000Z",
            ended_at: "2026-12-04T05:10:10.000Z",
            body_state: "available",
            body: { type: "reasoning", text: "Thinking through it", created_at: "2026-12-04T05:10:10.000Z" },
          },
        ],
      };

      const client = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } });
      client.setQueryData(["user-settings"], { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false });
      client.setQueryData(["config", null], { fields: [] });
      transport.getConfig.mockResolvedValue({ fields: [] });
      transport.getPendingMessages.mockResolvedValue([]);
      transport.getAgentQuestions.mockResolvedValue([]);
      transport.getToUser.mockResolvedValue({ content: null, version: null, modified_at: null, legacy_html: false });
      transport.getUserMessages.mockResolvedValue({ mode: "prefix", seen_id: 0, items: [] });
      transport.getRuntimeTimeline.mockResolvedValue(page);

      const pool = new RuntimeTimelinePool(transport, () => Date.now());
      pool.setVisibleRoster([{ agent_id: 501, display_to_user: true, last_active_at: serverNow }]);
      pool.handleConnectionEvent({ type: "open" });
      const un = pool.select(501, { isVisible: true });
      await act(async () => { await Promise.resolve(); await Promise.resolve(); });
      expect(pool.getView(501).fresh).toBe(true);
      expect(pool.getView(501).working).toBe(true);
      un();

      const { hub } = fakeStreamHub();
      function V2StatusHome({ status }: { status: "running" | "idling" }) {
        const timeline = useRuntimeTimeline(501, { isVisible: true });
        const props = homePageProps();
        const agent = makeAgent({ agent_id: 501, status, has_unread_user_messages: false });
        return (
          <HomePageView
            {...props}
            bfcacheId="v2-idle-stops-working"
            settings={{ settings: { ...USER_SETTING_DEFAULTS, "behavior.replySuggestions": false }, isLoading: false }}
            agents={{ ...props.agents, activeId: 501, activeAgent: agent, agents: [agent] }}
            timeline={timeline}
            TimelineView={TimelineView}
          />
        );
      }

      const wrapStatus = (status: "running" | "idling") => (
        <QueryClientProvider client={client}>
          <WallClockProvider wallNow={() => Date.now()}>
            <ApiProvider api={transport}>
              <StreamHubProvider hub={hub}>
                <RuntimeTimelinePoolProvider pool={pool}>
                  <TestStreamProvider>
                    <V2StatusHome status={status} />
                  </TestStreamProvider>
                </RuntimeTimelinePoolProvider>
              </StreamHubProvider>
            </ApiProvider>
          </WallClockProvider>
        </QueryClientProvider>
      );

      const view = renderWithBrowser(wrapStatus("running"));
      try {
        expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 13s");
        act(() => { vi.advanceTimersByTime(3_000); });
        expect(screen.getByTestId("turn-toggle").textContent).toContain("Working for 16s");

        view.rerender(wrapStatus("idling"));
        expect(pool.getView(501).working).toBe(true);
        const toggleTextAfterIdle = screen.getByTestId("turn-toggle").textContent;
        expect(toggleTextAfterIdle).not.toContain("Working");
        expect(toggleTextAfterIdle).toContain("Worked for 8s");
        expect(screen.queryByTestId("pending-live-activity-window")).toBeNull();

        act(() => { vi.advanceTimersByTime(5_000); });
        expect(screen.getByTestId("turn-toggle").textContent).toBe(toggleTextAfterIdle);
      } finally {
        view.unmount();
        pool.dispose();
        client.clear();
      }
    } finally {
      vi.useRealTimers();
    }
  });
});
