import { screen } from "@testing-library/react";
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
      {turn.items.map(({ item_id, payload }) => <div key={item_id}>{payload}</div>)}
      {turn.status}
      <button type="button" disabled={!turn.canStop}>Stop test turn</button>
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
