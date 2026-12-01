import { QueryClient } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { capabilitiesForHarness } from "@/test-support/harness-capabilities";
import { renderWithProviders } from "@/test-support/render";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { AgentRow } from "@/lib/contracts/types";
import type { ReactElement } from "react";
import { AGENTS_QUERY_KEY } from "@/lib/agents/use-agents";

import { FleetView } from "./fleet-view";

import { resetTransport, transport } from "@/test-support/fake-api";

// meiva:note
// The route hands its surfaces a `navigate`; a suite passes a spy, so a jump can be read
// without replacing `next/navigation`.
// meiva:link ui/web/src/docs/frontend-components/fleet-view.md
const navigate = vi.fn();
beforeEach(resetTransport);
afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

function wrap(ui: ReactElement, { agents = [] }: { agents?: AgentRow[] } = {}) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(AGENTS_QUERY_KEY, { agents, ancestors: [] });
  transport.getFleetGraph.mockResolvedValue({
    nodes: [],
    edges: [],
    snapshot_at: null,
  });
  return renderWithProviders(ui, {
    queryClient: qc,
    wallNow: () => Date.now(),
  });
}

function makeAgent(over: Partial<AgentRow> & { agent_id: number }): AgentRow {
  const harness = over.harness ?? "meiva";
  return {
    spawner: "user",
    harness,
    capabilities: capabilitiesForHarness(harness),
    fork_source_agent_id: null,
    status: "running",
    spawned_at: "2026-06-06T00:00:00Z",
    last_active_at: "2026-06-06T00:00:00Z", last_inbound_at: "2026-06-06T00:00:00Z",
    label: null,
    machine: "test",
    supports_vision: true,
    llm_model: null, reasoning_effort: null,
    has_pending_question: false, has_unread_user_messages: false,
    liveness_state: "online",
    ...over,
  };
}

describe("FleetView", () => {
  it("shows working/total counts and the graph surface", () => {
    const agents: AgentRow[] = [
      makeAgent({ agent_id: 1, label: "lead", status: "idling" }),
      makeAgent({ agent_id: 2, spawner: "agent:1", label: "worker" }),
      makeAgent({ agent_id: 3, spawner: "agent:1", status: "idling", display_to_user: false }),
    ];
    wrap(<FleetView navigate={navigate} />, { agents });
    expect(screen.getByText("1 working · 3 total")).toBeTruthy();
    expect(screen.getByLabelText("Agent graph legend")).toBeTruthy();
  });

  it("shows 0 working · 0 total when there are no agents", () => {
    const agents: AgentRow[] = [];
    wrap(<FleetView navigate={navigate} />, { agents });
    expect(screen.getByText("0 working · 0 total")).toBeTruthy();
  });

  it("root fills the pane width (flex-1) regardless of content (task #1066)", () => {
    // Regression: main is a row-flex landmark, so a root without flex-1
    // shrinks to its content max-width — clicking a short Inbox item
    // collapsed the whole fleet surface to the left ~60% of the viewport.
    const agents: AgentRow[] = [];
    const { container } = wrap(<FleetView navigate={navigate} />, { agents });
    const root = container.firstElementChild as HTMLElement;
    expect(root.classList.contains("flex-1")).toBe(true);
  });

  it("links the header back to the conversation", () => {
    const agents: AgentRow[] = [makeAgent({ agent_id: 1 })];
    wrap(<FleetView navigate={navigate} />, { agents });
    const link = screen.getByLabelText("Back to conversation");
    expect(link.getAttribute("href")).toBe("/");
  });

  it("has no Inbox, no Ask queue and no queue panel handle", () => {
    wrap(<FleetView navigate={navigate} />, { agents: [makeAgent({ agent_id: 1 })] });
    expect(screen.queryByText("Ask")).toBeNull();
    expect(screen.queryByLabelText("Collapse queue")).toBeNull();
    expect(screen.queryByLabelText("Expand queue")).toBeNull();
  });

});
