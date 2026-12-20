import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { NodeSystemStatus } from "@/lib/contracts/types";
import { renderWithApi as render } from "@/test-support/render";
import { resetTransport, transport } from "@/lib/transport/tests/fake-api";

import StatusPanel from "./status-panel";

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(<QueryClientProvider client={qc}>{ui}</QueryClientProvider>);
}

beforeEach(() => {
  vi.restoreAllMocks();
  resetTransport();
});

afterEach(cleanup);

describe("StatusPanel Node observations", () => {
  it("keeps the Machines table and reports only measured services", async () => {
    const observed = "";
    const status: NodeSystemStatus = {
      scope: "live_node_hosts", unavailable_hosts: [],
      observed_at: observed,
      full_cluster_status: "unavailable",
      nodes: [
        {
          node: "entry", state: "responding", observed_at: observed, agent_count: null, up_since_at: null,
          services: [
            { service: "entry_gateway", state: "responding", observed_at: observed },
            { service: "local_agent_host", state: "degraded", observed_at: observed },
          ],
        },
        {
          node: "peer", state: "unavailable", observed_at: observed, agent_count: null, up_since_at: null,
          services: [{ service: "agent_host_peer", state: "unavailable", observed_at: observed }],
        },
      ],
    };
    transport.nodeStatus.read.mockRejectedValueOnce(new Error("temporary")).mockResolvedValue(status);
    wrap(<StatusPanel />);
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    const card = await screen.findByTestId("status-machines-card");
    expect(within(card).getByText("Entry gateway · responding")).toBeTruthy();
    expect(within(card).getByText("Agent Host · degraded")).toBeTruthy();
    expect(within(card).getByText("Agent Host peer · probe unavailable")).toBeTruthy();
    expect(within(card).getAllByText("—")).toHaveLength(4);
    expect(screen.getByText(/Full cluster health, agent counts, and uptime are unavailable/)).toBeTruthy();
    expect(screen.queryByTestId("status-all-healthy")).toBeNull();
  });
});
