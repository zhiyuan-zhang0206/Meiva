import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it } from "vitest";

import { WallClockProvider } from "@/lib/transport/transport-context";
import { renderWithApi as render } from "@/test-support/render";
import { resetTransport, transport } from "@/test-support/fake-api";

import StatusPage from "./page";

beforeEach(() => {
  resetTransport();
  transport.getSystemStatus.mockResolvedValue({
    services: { items: [] },
    cluster: {
      current_machine: "ubuntu",
      current_serve_gateway: true,
      current_serve_agent_runner: true,
      current_serve_observability_station: false,
      current_paused: false,
      machines: [],
    },
  });
});

afterEach(cleanup);

describe("/insights/status compatibility route", () => {
  it("renders the slimmed StatusPanel directly", async () => {
    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <WallClockProvider wallNow={() => Date.now()}>
        <QueryClientProvider client={qc}>
          <StatusPage />
        </QueryClientProvider>
      </WallClockProvider>,
    );
    expect(await screen.findByTestId("status-grafana-links")).toBeTruthy();
  });
});
