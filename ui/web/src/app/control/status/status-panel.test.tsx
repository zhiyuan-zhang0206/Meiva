import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, screen, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import type { NodeSystemStatus, SystemStatus } from "@/lib/contracts/types";
import { ApiProvider, WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithApi as render } from "@/test-support/render";
import { resetTransport, transport } from "@/test-support/fake-api";

import StatusPanel from "./status-panel";

function wrap(ui: React.ReactElement) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <WallClockProvider wallNow={() => Date.now()}>
      <QueryClientProvider client={qc}>{ui}</QueryClientProvider>
    </WallClockProvider>,
  );
}

const STATUS_HEALTHY: SystemStatus = {
  services: {
    items: [
      { name: "gateway", label: "Gateway", online: true, pid: 123, detail: null },
      { name: "labeler", label: "Labeler", online: true, pid: 456, detail: null },
      { name: "memory_indexer", label: "Memory Indexer", online: null, pid: null, detail: null },
    ],
  },
  cluster: {
    current_machine: "ubuntu",
    current_serve_gateway: true,
    current_serve_agent_runner: true,
    current_serve_observability_station: true,
    current_paused: false,
    machines: [
      {
        name: "ubuntu",
        serve_gateway: true,
        serve_agent_runner: true,
        serve_observability_station: true,
        identity_mismatch: false,
        is_staging: false,
        gateway_url: "http://10.0.0.1:8000",
        up_since_at: new Date(Date.now() - 30_000).toISOString(),
        online: true,
        paused: false,
        head_sha: "abc1234def",
        shell_count: 0,
        agent_count: 5,
        session_count: 0,
        agent_groups: [],
        resource: null,
        agent_host_online: true,
        supervisor_online: true,
      },
      {
        name: "macmini",
        serve_gateway: false,
        serve_agent_runner: true,
        serve_observability_station: false,
        identity_mismatch: false,
        is_staging: false,
        gateway_url: "http://10.0.0.2:8000",
        up_since_at: new Date(Date.now() - 5 * 60_000).toISOString(),
        online: false,
        paused: null,
        head_sha: null,
        shell_count: 0,
        agent_count: 0,
        session_count: 0,
        agent_groups: [],
        resource: null,
        agent_host_online: null,
        supervisor_online: null,
      },
    ],
  },
};

beforeEach(() => {
  vi.restoreAllMocks();
  resetTransport();
  transport.getSystemStatus.mockResolvedValue(STATUS_HEALTHY);
});

afterEach(cleanup);


describe("StatusPanel Node observations", () => {
  it("keeps the Machines table and reports only measured services", async () => {
    const observed = "2026-12-13T10:41:56Z";
    const status: NodeSystemStatus = {
      scope: "live_node_hosts",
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
    const read = vi.fn().mockRejectedValueOnce(new Error("temporary")).mockResolvedValue(status);
    wrap(
      <ApiProvider api={{ ...transport, nodeStatus: { read, usage: vi.fn() } }}>
        <StatusPanel />
      </ApiProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    const card = await screen.findByTestId("status-machines-card");
    expect(within(card).getByText("Entry gateway · responding")).toBeTruthy();
    expect(within(card).getByText("Agent Host · degraded")).toBeTruthy();
    expect(within(card).getByText("Agent Host peer · probe unavailable")).toBeTruthy();
    expect(within(card).getAllByText("—")).toHaveLength(4);
    expect(screen.getByText(/Full cluster health, agent counts, and uptime are unavailable/)).toBeTruthy();
    expect(screen.queryByTestId("status-all-healthy")).toBeNull();
    expect(transport.getSystemStatus).not.toHaveBeenCalled();
  });
});
