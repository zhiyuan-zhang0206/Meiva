import { screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createLiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent } from "@/lib/transport/frozen-chat/live-wire";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import { renderWithProviders } from "@/test-support/render";

import { LIVE_FOCUS_WAIT_MS, LiveChat } from "./index";

const ROSTER = "/api/chat/live/agents";
const PARENT: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001", alias: "405", node: "mini", generation: 0,
  harness: "claude_code", capabilities: { submit: true, stop: true },
};
const HIDDEN: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000002", alias: "11614", node: "mini", generation: 0,
  harness: "claude_code", capabilities: { submit: true, stop: true },
};

function harness(answer: (path: string) => { agents: LiveChatAgent[]; incomplete_nodes?: string[] }) {
  const paths: string[] = [];
  const scope = { liveAgents: new Map() };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      paths.push(path);
      if (path.startsWith(ROSTER)) return Promise.resolve(answer(path));
      if (path.includes("/questions?")) return Promise.resolve({ open: [] });
      if (path.includes("/steps?")) return Promise.resolve({ steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve({ entries: [], next_before_id: null });
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  function Surface() {
    const live = useLiveChatView();
    return (
      <div>
        <div data-testid="loading">{String(live?.loading)}</div>
        <div data-testid="continuing">{live?.continuation?.agent ?? ""}</div>
      </div>
    );
  }
  renderWithProviders(<LiveChat client={client} getJournal={() => null}><Surface /></LiveChat>, { wallNow: Date.now });
  return paths;
}

let previousActiveId: ReturnType<typeof useStore.getState>["activeId"];

beforeEach(() => {
  resetTransport();
  previousActiveId = useStore.getState().activeId;
});

afterEach(() => {
  vi.useRealTimers();
  useStore.getState().setActiveId(previousActiveId);
});

// meiva:note
// A hidden worker is not a plain roster row. Opened by its alias, the roster is asked again with
// that alias as its focus, the host lists the worker, and the conversation opens.
it("opens a hidden worker the plain roster does not list by asking for it as the focus", async () => {
  useStore.getState().setActiveId(11614);
  const paths = harness((path) => ({ agents: path.endsWith("?focus=11614") ? [PARENT, HIDDEN] : [PARENT] }));
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(HIDDEN.agent));
  expect(paths.filter((path) => path.startsWith(ROSTER))).toContain(`${ROSTER}?focus=11614`);
  expect(screen.getByTestId("loading").textContent).toBe("false");
});

it("does not ask for a focus when the opened Agent is already listed", async () => {
  useStore.getState().setActiveId(405);
  const paths = harness(() => ({ agents: [PARENT] }));
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(PARENT.agent));
  expect(paths.filter((path) => path.startsWith(ROSTER)).every((path) => path === ROSTER)).toBe(true);
});

// meiva:note
// An Agent no host answers for, while a node stays incomplete, used to keep the view loading
// forever. The wait is bounded: the view then reports the conversation unavailable.
it("stops loading an Agent no host lists after the bounded wait", async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true });
  useStore.getState().setActiveId(99999);
  harness(() => ({ agents: [PARENT], incomplete_nodes: ["air"] }));
  await waitFor(() => expect(screen.getByTestId("loading").textContent).toBe("true"));
  await vi.advanceTimersByTimeAsync(LIVE_FOCUS_WAIT_MS + 100);
  await waitFor(() => expect(screen.getByTestId("loading").textContent).toBe("false"));
  expect(screen.getByTestId("continuing").textContent).toBe("");
});
