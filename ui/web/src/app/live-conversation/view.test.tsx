import { act, fireEvent, screen } from "@testing-library/react";
import { expect, it } from "vitest";

import { createLiveChatClient, type LiveChatClient } from "@/lib/transport/frozen-chat/live";
import type { LiveChatAgent, LiveTurn } from "@/lib/transport/frozen-chat/live-wire";
import { renderWithProviders } from "@/test-support/render";

import { useLiveConversation } from "./view";

const agent: LiveChatAgent = {
  agent: "0190a000-0000-7000-8000-000000000001",
  alias: "228",
  generation: 0,
  node: "mini",
  harness: "claude_code",
  capabilities: { submit: true, stop: true },
};

const initial: LiveTurn = {
  inbox_id: 1,
  inbox_id_decimal: "1",
  generation: 0,
  input: "A current message",
  input_source: "operator",
  status: "completed",
  reply: "The complete answer",
  cancel_requested: false,
};

function ConversationStatus({ client }: { client: LiveChatClient }) {
  const turn = useLiveConversation(agent, client, null);
  return (
    <>
      {turn.items.map(({ item_id, payload }) => <div key={item_id} data-testid="conversation-item">{payload}</div>)}
      {turn.status}
      <button type="button" disabled={!turn.canStop}>Stop test turn</button>
      {turn.hasMoreOlder && <button type="button" onClick={() => turn.loadOlder(true)}>Load earlier test messages</button>}
    </>
  );
}

function renderTurn(entry: LiveTurn) {
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const client = createLiveChatClient(
    () => scope,
    () => Promise.resolve({ entries: [entry], next_before_id: null }),
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  return renderWithProviders(<ConversationStatus client={client} />);
}

it("shows the answer without a separate success status", async () => {
  renderTurn(initial);
  expect(await screen.findByText("The complete answer")).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
});

it.each([
  ["received", "Received"],
  ["running", "Running"],
  ["failed", "Failed"],
  ["reconciliation_required", "Needs reconciliation"],
] as const)("shows a %s turn and preserves its stop availability", async (status, notice) => {
  renderTurn({ ...initial, status, reply: null });
  expect((await screen.findByRole("status")).textContent).toBe(notice);
  expect(screen.getByRole("button", { name: "Stop test turn" }).hasAttribute("disabled")).toBe(status !== "running");
});

it("keeps the unavailable-reply notice after the turn completes", async () => {
  renderTurn({ ...initial, reply: null, reply_unavailable: true });
  expect(await screen.findByText("Provider evidence for this reply is currently unavailable.")).toBeTruthy();
  expect(screen.queryByRole("status")).toBeNull();
});


it("uses a separate opaque cursor after the oldest live page and keeps earlier pages through live refresh", async () => {
  const scope = { roster: null, liveAgents: new Map([[agent.agent, agent]]) };
  const queries: URLSearchParams[] = [];
  const client = createLiveChatClient(
    () => scope,
    (path) => {
      const query = new URL(path, "https://fixture.test").searchParams;
      queries.push(query);
      const prior = query.get("before_prior_id");
      if (prior === "older:1") return Promise.resolve({
        entries: [], next_before_id: null, next_before_prior_id: null, prior_messages: [
          { id: "a".repeat(64), role: "user", content: "Oldest fixture message", created_at: "2026-01-15T08:00:00Z" },
        ],
      });
      const before = query.get("before_id");
      if (before === "2") return Promise.resolve({
        entries: [initial], next_before_id: null, next_before_prior_id: "older:1", prior_messages: [
          { id: "b".repeat(64), role: "assistant", content: "Newest old fixture message", created_at: "2026-01-15T08:00:01Z" },
        ],
      });
      return Promise.resolve({ entries: [{ ...initial, inbox_id: 2, inbox_id_decimal: "2", input: "Latest live question" }], next_before_id: 2 });
    },
    (_path, signal) => new Promise<void>((resolve) => {
      signal.addEventListener("abort", () => resolve(), { once: true });
    }),
  );
  const { queryClient } = renderWithProviders(<ConversationStatus client={client} />);
  await screen.findByText("Latest live question");
  expect(screen.queryByText("Newest old fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Newest old fixture message");
  expect(screen.queryByText("Oldest fixture message")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Load earlier test messages" }));
  await screen.findByText("Oldest fixture message");
  expect(screen.getAllByTestId("conversation-item").slice(0, 3).map((row) => row.textContent))
    .toEqual(["Oldest fixture message", "Newest old fixture message", "A current message"]);
  expect(queries.map((query) => [query.get("before_id"), query.get("before_prior_id")])).toEqual([
    [null, "latest"], ["2", "latest"], [null, "older:1"],
  ]);

  await act(() => queryClient.invalidateQueries({ queryKey: ["original-chat", "live-timeline"] }));
  expect(screen.getAllByText("Oldest fixture message")).toHaveLength(1);
  expect(queries.filter((query) => query.get("before_prior_id") === "older:1")).toHaveLength(1);
});
