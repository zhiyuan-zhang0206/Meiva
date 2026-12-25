import { act, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";

import { createLiveChatClient } from "@/lib/transport/host/live";
import type { LiveChatAgent } from "@/lib/transport/host/live-wire";
import { useLiveChatView } from "@/lib/transport/transport-context";
import { useStore } from "@/lib/state/store";
import { fakeAgentList, type ListSnapshot } from "@/lib/transport/host/tests/agent-list";
import { resetTransport } from "@/lib/transport/tests/fake-api";
import { renderWithProviders } from "@/test-support/render";

import { LiveChat } from "../index";

const PARENT: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001", alias: "305", node: "mini",
  harness: "claude_code", capabilities: { stop: true },
};
const HIDDEN: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000002", alias: "11001", node: "mini",
  harness: "claude_code", capabilities: { stop: true },
};

function harness(answer: (focus: string | null) => ListSnapshot) {
  const list = fakeAgentList(answer);
  const scope = { roster: null };
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      if (path.split("?")[0].endsWith("/questions")) return Promise.resolve({ open: [] });
      if (path.split("?")[0].endsWith("/steps")) return Promise.resolve({ goal: null, steps: [], updated_at: null, max_visible_items: 6 });
      if (path.includes("/timeline?")) return Promise.resolve({ entries: [], next_cursor: null });
      throw new Error(`Unexpected request: ${path}`);
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
    list.open,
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
  renderWithProviders(<LiveChat client={client}><Surface /></LiveChat>, { wallNow: Date.now });
  return list;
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
// A hidden Agent is listed only for the stream that names it.
it("opens a hidden worker the plain list does not have by naming it on the stream", async () => {
  useStore.getState().setActiveId(11001);
  const list = harness((focus) => ({ agents: focus === "11001" ? [PARENT, HIDDEN] : [PARENT] }));
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(HIDDEN.agent));
  expect(list.paths.at(-1)).toContain("?focus=11001");
  expect(list.held).toBe(1);
  expect(screen.getByTestId("loading").textContent).toBe("false");
});

it("stops loading when the open Agent is not listed and a Host is unreachable", async () => {
  useStore.getState().setActiveId(99999);
  harness(() => ({ agents: [PARENT], unavailable_hosts: ["air"] }));
  await waitFor(() => expect(screen.getByTestId("loading").textContent).toBe("false"));
  expect(screen.getByTestId("continuing").textContent).toBe("");
  expect(useStore.getState().activeId).toBe(99999);
});

it("keeps the open conversation's row while its Host is unreachable", async () => {
  useStore.getState().setActiveId(305);
  let unreachable = false;
  const list = harness(() => unreachable ? { agents: [], unavailable_hosts: ["mini"] } : { agents: [PARENT] });
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(PARENT.agent));
  unreachable = true;
  act(() => list.push());
  await waitFor(() => expect(list.paths.at(-1)).toContain("?focus=305"));
  expect(screen.getByTestId("continuing").textContent).toBe(PARENT.agent);
});

it("lets the row go once its Host answers without it", async () => {
  useStore.getState().setActiveId(305);
  let removed = false;
  const list = harness(() => ({ agents: removed ? [] : [PARENT], releases: { mini: "r1" } }));
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(PARENT.agent));
  removed = true;
  act(() => list.push());
  await waitFor(() => expect(screen.getByTestId("continuing").textContent).toBe(""));
});
