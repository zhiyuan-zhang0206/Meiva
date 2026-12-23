import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { useStore } from "@/lib/state/store";
import { createHostApi } from "@/lib/transport/host/api";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { nodeBrowserOrigin, nodeSessionFetch } from "@/lib/transport/host/node-session-test-mock";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import type { HttpTransport } from "@/lib/transport/transport";
import { ApiProvider } from "@/lib/transport/transport-context";

import { HomePageRoot } from "./page";
import { cleanupHomePageTest, wrap } from "./page-test-mock";
import { LiveChat } from "./live-conversation";

// meiva:note
// A failed send, stop, steps read or timeline read puts no banner above the Composer, and
// a failed send keeps the draft.
const AGENT: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000305", alias: "305", node: "main-mini",
  harness: "claude_code", capabilities: { stop: true },
};
const REMOVED_BANNERS = /Could not confirm|Dismiss send error|stop request|Agent steps are unavailable|The conversation is unavailable/;

async function open(timeline: () => Response) {
  const requests: string[] = [];
  const fetch: HttpTransport["fetch"] = (path, init) => {
    requests.push(path);
    if (path.startsWith("/api/chat/live/agents?") || path === "/api/chat/live/agents") {
      return Promise.resolve(Response.json({ agents: [AGENT], unavailable_hosts: [] }));
    }
    if (path.includes("/stream")) {
      return Promise.resolve(new Response(new ReadableStream<Uint8Array>({
        start(controller) {
          init.signal?.addEventListener("abort", () => controller.close(), { once: true });
        },
      }), { headers: { "content-type": "text/event-stream" } }));
    }
    if (path.includes("/timeline?")) return Promise.resolve(timeline());
    if (path.includes("/activity?")) {
      const hours = Number(new URL(path, "http://fake.local").searchParams.get("hours"));
      return Promise.resolve(Response.json({
        agent_id: 305, window_hours: hours, applied_window_hours: hours,
        cost: {
          cost_usd: 0, cost_usd_api: 0, cost_usd_subscription: 0,
          unpriced_calls: 0, unpriced_calls_api: 0, unpriced_calls_subscription: 0,
          llm_calls: 0, incomplete_usage_reports: 0, tokens_in: 0, tokens_out: 0,
          tokens_cached: 0, tokens_reasoning: 0, cache_hit_pct: null,
        },
      }));
    }
    if (path.endsWith("/questions")) return Promise.resolve(Response.json({ open: [] }));
    return Promise.resolve(Response.json({ detail: "The agent's host is temporarily unreachable." }, { status: 503 }));
  };
  const api = createHostApi({ fetch: nodeSessionFetch(fetch) }, vi.fn(), nodeBrowserOrigin);
  await api.login("fixture");
  useStore.getState().setActiveId(AGENT.agent);
  wrap(
    <ApiProvider api={api}>
      <LiveChat client={api.liveChat}><HomePageRoot bfcacheId="_b_silent_" /></LiveChat>
    </ApiProvider>,
  );
  const requested = (suffix: string) => requests.filter((path) => path.split("?")[0].endsWith(suffix)).length;
  return { requested };
}

// Lets an answered request reach the screen.
async function expectNoBanner() {
  await act(async () => { await new Promise((resolve) => setTimeout(resolve, 50)); });
  expect(screen.queryByRole("alert")).toBeNull();
  expect(document.body.textContent).not.toMatch(REMOVED_BANNERS);
}

describe("live conversation failures", () => {
  afterEach(() => {
    cleanupHomePageTest();
    resetTransport();
    useStore.getState().setActiveId(null);
  });

  it("keeps the draft and shows no banner when steps, stop and send fail", async () => {
    const { requested } = await open(() => Response.json({
      head_seq: "0", head_rev: "0", items: [], next_before_seq: null, next_after_seq: null,
      active_turn_id: "turn-1", run_status: "running", working: true, server_now: "2026-12-21T00:00:00Z",
    }));
    const button = () => screen.getByTestId("composer-send");
    await waitFor(() => expect(button().getAttribute("aria-label")).toBe("Stop current turn"));
    await waitFor(() => expect(requested("/steps")).toBe(1));

    fireEvent.click(button());
    await waitFor(() => expect(requested("/cancel")).toBe(1));
    await expectNoBanner();

    const input = screen.getByTestId<HTMLTextAreaElement>("composer-input");
    fireEvent.change(input, { target: { value: "Keep this draft" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(requested("/inbox")).toBe(1));
    await expectNoBanner();
    expect(input.value).toBe("Keep this draft");
  });

  it("shows no banner when the conversation cannot be loaded", async () => {
    let failed = 0;
    await open(() => {
      failed += 1;
      return new Response(null, { status: 503 });
    });
    await waitFor(() => expect(failed).toBe(1));
    await expectNoBanner();
  });
});
