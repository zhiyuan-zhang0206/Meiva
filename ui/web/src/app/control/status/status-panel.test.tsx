import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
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

describe("StatusPanel polling", () => {
  it("refetches /api/status every 15 seconds while mounted", async () => {
    vi.useFakeTimers();
    const view = wrap(<StatusPanel />);
    try {
      await act(async () => {
        await Promise.resolve();
      });
      expect(transport.getSystemStatus).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(14_999);
      });
      expect(transport.getSystemStatus).toHaveBeenCalledTimes(1);

      await act(async () => {
        await vi.advanceTimersByTimeAsync(1);
      });
      expect(transport.getSystemStatus).toHaveBeenCalledTimes(2);
    } finally {
      view.unmount();
      vi.useRealTimers();
    }
  });
});

describe("StatusPanel slimmed layout", () => {
  it("renders a single compact Machines table covering gateway and runners without noisy daemon PIDs", async () => {
    wrap(<StatusPanel />);
    const card = await screen.findByTestId("status-machines-card");
    expect(card.textContent).toMatch(/ubuntu/);
    expect(card.textContent).toMatch(/gateway/);
    expect(card.textContent).toMatch(/macmini/);
    expect(card.textContent).toMatch(/5/);
    expect(card.textContent).toMatch(/online/);
    expect(card.textContent).toMatch(/offline/);
    expect(screen.queryByText(/this host:/i)).toBeNull();
    expect(screen.queryByTestId("gateway-card-ubuntu")).toBeNull();
    expect(screen.queryByText("PID 123")).toBeNull();
    expect(screen.queryByText("PID 456")).toBeNull();
    expect(screen.queryByText("Labeler")).toBeNull();
    expect(screen.getByTestId("status-all-healthy").textContent).toMatch(/All services healthy/);
    expect(screen.queryByTestId("status-health-issues")).toBeNull();
  });

  it("renders Grafana Metrics and Alerts external links cleanly", async () => {
    wrap(<StatusPanel />);
    await screen.findByTestId("status-machines-card");
    const metrics = screen.getByRole("link", { name: "Grafana Metrics" });
    expect(metrics.getAttribute("href")).toContain("/grafana/d/meiva-ops-main");
    expect(metrics.getAttribute("target")).toBe("_blank");
    expect(metrics.getAttribute("rel")).toBe("noreferrer");

    const alerts = screen.getByRole("link", { name: "Alerts" });
    expect(alerts.getAttribute("href")).toContain("/grafana/alerting/groups");
    expect(alerts.getAttribute("target")).toBe("_blank");
    expect(alerts.getAttribute("rel")).toBe("noreferrer");
  });

  it("surfaces exception-only service health warnings for offline daemons and degraded host probes", async () => {
    transport.getSystemStatus.mockResolvedValue({
      ...STATUS_HEALTHY,
      services: {
        items: [
          { name: "gateway", label: "Gateway", online: true, pid: 123, detail: null },
          { name: "labeler", label: "Labeler", online: false, pid: null, detail: "crashed" },
        ],
      },
      cluster: {
        ...STATUS_HEALTHY.cluster,
        machines: [
          { ...STATUS_HEALTHY.cluster.machines[0], supervisor_online: false },
          STATUS_HEALTHY.cluster.machines[1],
        ],
      },
    });
    wrap(<StatusPanel />);
    const issues = await screen.findByTestId("status-health-issues");
    expect(issues.textContent).toMatch(/Labeler/);
    expect(issues.textContent).toMatch(/crashed/);
    expect(issues.textContent).toMatch(/ubuntu/);
    expect(issues.textContent).toMatch(/supervisor offline/);
    expect(issues.textContent).not.toMatch(/PID 123/);
    expect(screen.queryByTestId("status-all-healthy")).toBeNull();
  });

  it("renders staging badge, stopped state, code drift warning, and unknown status correctly", async () => {
    transport.getSystemStatus.mockResolvedValue({
      ...STATUS_HEALTHY,
      cluster: {
        ...STATUS_HEALTHY.cluster,
        machines: [
          {
            ...STATUS_HEALTHY.cluster.machines[0],
            running_sha: "111222333",
            is_staging: true,
          },
          {
            ...STATUS_HEALTHY.cluster.machines[1],
            stopped_at: new Date(Date.now() - 60_000).toISOString(),
          },
          {
            ...STATUS_HEALTHY.cluster.machines[1],
            name: "runner-unknown",
            online: true,
            paused: null,
          },
        ],
      },
    });
    wrap(<StatusPanel />);
    await screen.findByTestId("status-machines-card");
    expect(screen.getByText(/⚠1112223/)).toBeTruthy();
    expect(screen.getByText("staging")).toBeTruthy();
    expect(screen.getByText("stopped")).toBeTruthy();
    const unknown = screen.getByText("status unknown");
    expect(unknown.className).toContain("text-muted-foreground");
    expect(unknown.className).not.toContain("text-green");
  });

  it("shows loading spinner, quiet retry error, and empty-machines states", async () => {
    transport.getSystemStatus.mockReturnValue(new Promise(() => undefined));
    const { container, unmount } = wrap(<StatusPanel />);
    await waitFor(() => expect(container.querySelector(".animate-spin")).toBeTruthy());
    unmount();

    transport.getSystemStatus.mockRejectedValue(new Error("status 500"));
    const errView = wrap(<StatusPanel />);
    await screen.findByText(/Couldn't reach the gateway/);
    expect(screen.queryByText(/status 500/)).toBeNull();
    errView.unmount();

    transport.getSystemStatus.mockResolvedValue({
      ...STATUS_HEALTHY,
      cluster: { ...STATUS_HEALTHY.cluster, machines: [] },
    });
    wrap(<StatusPanel />);
    await screen.findByText(/no host has run/);
  });
});


describe("StatusPanel Node observations", () => {
  it("keeps the Machines table and reports only measured services", async () => {
    const observed = "2026-12-13T10:41:56Z";
    const status: NodeSystemStatus = {
      scope: "live_node_owners",
      observed_at: observed,
      full_cluster_status: "unavailable",
      nodes: [
        {
          node: "entry", state: "responding", observed_at: observed, agent_count: null, up_since_at: null,
          services: [
            { service: "entry_gateway", state: "responding", observed_at: observed },
            { service: "local_agent_owner", state: "degraded", observed_at: observed },
          ],
        },
        {
          node: "peer", state: "unavailable", observed_at: observed, agent_count: null, up_since_at: null,
          services: [{ service: "agent_owner_peer", state: "unavailable", observed_at: observed }],
        },
      ],
    };
    const read = vi.fn().mockRejectedValueOnce(new Error("temporary")).mockResolvedValue(status);
    wrap(
      <ApiProvider frozenChat api={{ ...transport, nodeStatus: { read, usage: vi.fn() } }}>
        <StatusPanel />
      </ApiProvider>,
    );
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    const card = await screen.findByTestId("status-machines-card");
    expect(within(card).getByText("Entry gateway · responding")).toBeTruthy();
    expect(within(card).getByText("Agent owner · degraded")).toBeTruthy();
    expect(within(card).getByText("Agent owner peer · probe unavailable")).toBeTruthy();
    expect(within(card).getAllByText("—")).toHaveLength(4);
    expect(screen.getByText(/Full cluster health, agent counts, and uptime are unavailable/)).toBeTruthy();
    expect(screen.queryByTestId("status-all-healthy")).toBeNull();
    expect(transport.getSystemStatus).not.toHaveBeenCalled();
  });
});
