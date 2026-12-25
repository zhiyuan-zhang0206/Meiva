import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it } from "vitest";

import { noAgentList } from "@/lib/transport/host/tests/agent-list";
import { createLiveChatClient, type LiveChatFrame } from "@/lib/transport/host/live";
import type { LiveChatAgent, TimelineItemV4, TimelinePageV4 } from "@/lib/transport/host/live-wire";
import { PageProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { deferred, type Deferred } from "@/test-support/deferred";
import { fakePagePort } from "@/test-support/page";
import { renderWithBrowser } from "@/test-support/render";

import { useLiveConversation } from "../view";

const agentA: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000459104",
  node: "mini", harness: "claude_code", alias: "9104",
  capabilities: { stop: true },
};
const agentB: LiveChatAgent = { ...agentA, agent: "0190a000-0000-7000-8000-000000450221", alias: "221" };

function item(seq: number, payload: string, overrides: Partial<TimelineItemV4> = {}): TimelineItemV4 {
  return {
    item_id: `i${seq}`, seq: String(seq), rev: String(seq), kind: "assistant_message",
    status: "completed", show_timestamp: true, payload, body_state: "available",
    created_at: "2026-12-21T00:00:00Z", meta: {},
    ...overrides,
  };
}

function page(items: readonly TimelineItemV4[], overrides: Partial<TimelinePageV4> = {}): TimelinePageV4 {
  return {
    head_seq: items.at(-1)?.seq ?? "0",
    head_rev: items.at(-1)?.rev ?? "0",
    items: [...items],
    next_before_seq: null,
    next_after_seq: null,
    active_turn_id: null,
    run_status: "idle",
    server_now: "2026-12-21T00:00:05Z",
    ...overrides,
  };
}

interface Read {
  readonly path: string;
  readonly reply: Deferred<TimelinePageV4>;
}

interface Stream {
  readonly path: string;
  readonly emit: (frame: LiveChatFrame) => void;
  readonly signal: AbortSignal;
}

interface Frame {
  readonly agent: string;
  readonly loading: boolean;
  readonly revalidating: boolean;
  readonly rows: readonly string[];
}

// Every timeline read stays unanswered until the test answers it.
function mount() {
  const reads: Read[] = [];
  const streams: Stream[] = [];
  const renders: Frame[] = [];
  const session = { roster: { agents: [agentA, agentB], unavailableHosts: [], pendingHosts: [], hosts: {}, carried: new Set<never>() } };
  const client = createLiveChatClient(
    () => session,
    (path) => {
      if (path.includes("/questions")) return Promise.resolve({ open: [] });
      if (path.includes("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      const reply = deferred<TimelinePageV4>();
      reads.push({ path, reply });
      return reply.promise;
    },
    (path, signal, emit) => {
      streams.push({ path, emit, signal });
      return new Promise<void>((resolve) => signal.addEventListener("abort", () => resolve(), { once: true }));
    },
    noAgentList,
  );
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });

  function Harness({ active }: { readonly active: LiveChatAgent }) {
    const conv = useLiveConversation(active, client);
    const rows = conv.items.map((row) => row.payload);
    renders.push({ agent: active.agent, loading: conv.loading, revalidating: conv.revalidating, rows });
    return (
      <>
        <div data-testid="rows">{rows.join("|")}</div>
        <div data-testid="loading">{String(conv.loading)}</div>
        <button type="button" onClick={() => conv.loadOlder(true)}>Older</button>
        <div data-testid="available">{String(conv.available)}</div>
      </>
    );
  }
  const port = fakePagePort();
  const view = (active: LiveChatAgent) => (
    <PageProvider page={port}>
      <WallClockProvider wallNow={() => Date.parse("2026-12-21T00:00:05Z")}>
        <QueryClientProvider client={queryClient}>
          <Harness active={active} />
        </QueryClientProvider>
      </WallClockProvider>
    </PageProvider>
  );
  const { rerender } = renderWithBrowser(view(agentA));
  const readsOf = (agent: LiveChatAgent) => reads.filter((read) => read.path.includes(agent.agent));
  const streamOf = (agent: LiveChatAgent) => streams.findLast((stream) => stream.path.includes(agent.agent));
  return {
    queryClient,
    renders,
    readsOf,
    streamOf,
    rows: () => screen.getByTestId("rows").textContent,
    open: (agent: LiveChatAgent) => rerender(view(agent)),
    async answer(agent: LiveChatAgent, index: number, reply: TimelinePageV4) {
      await waitFor(() => expect(readsOf(agent).length).toBeGreaterThan(index));
      await act(async () => {
        readsOf(agent)[index].reply.resolve(reply);
        await Promise.resolve();
      });
    },
  };
}

async function visitBoth(view: ReturnType<typeof mount>, first: TimelinePageV4) {
  await view.answer(agentA, 0, first);
  await waitFor(() => expect(view.streamOf(agentA)).toBeDefined());
  view.open(agentB);
  await view.answer(agentB, 0, page([item(1, "from B")]));
  await waitFor(() => expect(view.rows()).toBe("from B"));
}

describe("useLiveConversation switch-back", () => {
  it("renders the retained rows in the first frame, before any read answers", async () => {
    const view = mount();
    await visitBoth(view, page([item(1, "first"), item(2, "second")]));
    view.renders.length = 0;

    view.open(agentA);

    expect(view.rows()).toBe("first|second");
    expect(screen.getByTestId("loading").textContent).toBe("false");
    expect(view.renders.length).toBeGreaterThan(0);
    for (const frame of view.renders) {
      expect(frame).toEqual({ agent: agentA.agent, loading: false, revalidating: true, rows: ["first", "second"] });
    }
    // The stream resumes from the retained revision while the tail is read again.
    await waitFor(() => expect(view.streamOf(agentA)?.signal.aborted).toBe(false));
    expect(view.streamOf(agentA)?.path).toContain("after_rev=2");
  });

  it("keeps streamed text across the switch and appends the deltas that follow", async () => {
    const view = mount();
    await view.answer(agentA, 0, page([item(1, "first")]));
    await waitFor(() => expect(view.streamOf(agentA)).toBeDefined());
    const streaming = item(2, "Hel", { status: "streaming" });
    act(() => {
      view.streamOf(agentA)?.emit({ type: "item_upsert", rev: "2", delta_seq: 0, item: streaming });
      view.streamOf(agentA)?.emit({ type: "item_delta", item_id: "i2", base_rev: "2", delta_seq: 1, delta: "lo" });
    });
    await waitFor(() => expect(view.rows()).toBe("first|Hello"));
    view.open(agentB);
    await view.answer(agentB, 0, page([item(1, "from B")]));

    view.open(agentA);
    expect(view.rows()).toBe("first|Hello");

    // The page's copy of the streaming row is older than the held text.
    await view.answer(agentA, 1, page([item(1, "first"), streaming], { head_rev: "2" }));
    await waitFor(() => expect(view.renders.at(-1)?.revalidating).toBe(false));
    act(() => {
      view.streamOf(agentA)?.emit({ type: "item_delta", item_id: "i2", base_rev: "2", delta_seq: 2, delta: " world" });
    });
    await waitFor(() => expect(view.rows()).toBe("first|Hello world"));
  });

  it("merges the revalidated tail into the loaded pages without blanking them", async () => {
    const view = mount();
    await view.answer(agentA, 0, page([item(5, "five")], { next_before_seq: "5" }));
    // Older does nothing until the page it continues from is rendered.
    await waitFor(() => expect(view.rows()).toBe("five"));
    fireEvent.click(screen.getByRole("button", { name: "Older" }));
    await view.answer(agentA, 1, page([item(4, "four")], { head_rev: "5" }));
    await waitFor(() => expect(view.rows()).toBe("four|five"));
    view.open(agentB);
    await view.answer(agentB, 0, page([item(1, "from B")]));
    view.renders.length = 0;

    view.open(agentA);
    await view.answer(agentA, 2, page([item(5, "five"), item(6, "six")], { next_before_seq: "5" }));

    await waitFor(() => expect(view.rows()).toBe("four|five|six"));
    for (const frame of view.renders) {
      expect(frame.loading).toBe(false);
      expect(frame.rows.slice(0, 2)).toEqual(["four", "five"]);
    }
  });

  it("keeps the rows on screen through a stream resync and a failed read", async () => {
    const view = mount();
    await visitBoth(view, page([item(1, "first")]));
    view.open(agentA);
    await view.answer(agentA, 1, page([item(1, "first")]));
    await waitFor(() => expect(view.streamOf(agentA)?.signal.aborted).toBe(false));
    view.renders.length = 0;

    act(() => {
      view.streamOf(agentA)?.emit({ type: "resync", head_seq: "1", head_rev: "1", reason: "slow_consumer" });
    });
    await waitFor(() => expect(view.readsOf(agentA)).toHaveLength(3));
    await act(async () => {
      view.readsOf(agentA)[2].reply.reject(new TypeError("network down"));
      await Promise.resolve();
    });

    await waitFor(() => expect(screen.getByTestId("available").textContent).toBe("false"));
    for (const frame of view.renders) expect(frame.rows).toEqual(["first"]);
  });

  it("lets the switch-back read finish when the resumed stream asks for a resync", async () => {
    const view = mount();
    await visitBoth(view, page([item(1, "first")]));
    view.open(agentA);
    await waitFor(() => expect(view.streamOf(agentA)?.signal.aborted).toBe(false));

    act(() => {
      view.streamOf(agentA)?.emit({ type: "resync", head_seq: "900", head_rev: "900", reason: "cursor_behind" });
    });
    expect(view.readsOf(agentA)).toHaveLength(2);
    await view.answer(agentA, 1, page([item(900, "latest")], { next_before_seq: "900" }));

    await waitFor(() => expect(view.rows()).toBe("latest"));
  });

  it("puts an older page that answers after a switch into its own conversation", async () => {
    const view = mount();
    await view.answer(agentA, 0, page([item(5, "five")], { next_before_seq: "5" }));
    // Older does nothing until the page it continues from is rendered.
    await waitFor(() => expect(view.rows()).toBe("five"));
    fireEvent.click(screen.getByRole("button", { name: "Older" }));
    view.open(agentB);
    await view.answer(agentB, 0, page([item(9, "from B")]));
    await view.answer(agentA, 1, page([item(4, "four")], { head_rev: "5" }));
    expect(view.rows()).toBe("from B");

    view.open(agentA);
    expect(view.rows()).toBe("four|five");
  });

  it("drops every retained timeline when the session ends", async () => {
    const view = mount();
    await visitBoth(view, page([item(1, "first")]));

    // What Providers does on logout and on a 401.
    act(() => view.queryClient.clear());
    view.open(agentA);

    expect(view.rows()).toBe("");
    expect(screen.getByTestId("loading").textContent).toBe("true");
  });
});
